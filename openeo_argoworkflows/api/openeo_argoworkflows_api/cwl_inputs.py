"""Parse a CWL document's `inputs:` block into a schema for the Web Editor (#129).

API-side counterpart to the executor's #127 auto-wiring. The executor fills
`job_id`/`user_id`/`openeo_data` at run time; here we expose the same input
schema *before* submission so the editor can render a `context` form and flag
the inputs the backend fills automatically.

NOTE: this duplicates the pure parsing logic in the executor's
`extra_processes/process_implementations/cwl.py` (#127). The two images have
separate build contexts and cannot share a module today — keep them in sync.
Tracked as tech debt: unify into a shared package once a dev env exists.
"""

import ipaddress
import socket
import urllib.parse
import urllib.request

import yaml

# CWL inputs the executor auto-fills from the openEO execution context (#127).
# The editor uses these flags to hide/grey the corresponding fields.
AUTO_FILLED_INPUTS = ("job_id", "user_id", "openeo_data")

# Cap remote CWL downloads so a hostile/huge URL can't exhaust memory.
_MAX_CWL_BYTES = 1 * 1024 * 1024  # 1 MiB


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: a public URL must not bounce us to an internal host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Redirects are not allowed when fetching CWL")


def _assert_public_host(url: str) -> None:
    """SSRF guard: the URL's host must resolve only to public addresses.

    Blocks loopback, private (10/8, 172.16/12, 192.168/16, fc00::/7),
    link-local (incl. cloud metadata 169.254.169.254), reserved, multicast
    and unspecified addresses.
    """
    host = urllib.parse.urlsplit(url).hostname
    if not host:
        raise ValueError("URL has no host")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise ValueError(f"Cannot resolve host '{host}'") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise ValueError(f"Host '{host}' resolves to a non-public address")


def fetch_cwl_text(url: str, timeout: int = 15) -> str:
    """Download a CWL document over http(s). Patched out in tests.

    SSRF guard: only http/https, only hosts that resolve to public
    addresses, and no redirects.
    """
    scheme = url.split("://", 1)[0].lower() if "://" in url else ""
    if scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme '{scheme}': only http/https allowed")
    _assert_public_host(url)
    opener = urllib.request.build_opener(_NoRedirect)
    with opener.open(url, timeout=timeout) as resp:  # noqa: S310 (checked above)
        return resp.read(_MAX_CWL_BYTES + 1).decode("utf-8")


def load_cwl_doc(text: str) -> dict:
    """Parse CWL text to a dict, resolving $graph packages to the run entry.

    For a $graph package, returns the tool/workflow the executor would run
    (the entry whose id is 'main' / '#main'), falling back to the first
    CommandLineTool/Workflow, then the first entry. Returns {} if the document
    can't be parsed into a mapping.
    """
    doc = yaml.safe_load(text)
    if not isinstance(doc, dict):
        return {}
    if "$graph" in doc:
        entries = [e for e in (doc.get("$graph") or []) if isinstance(e, dict)]
        for entry in entries:
            if str(entry.get("id", "")).lstrip("#") == "main":
                return entry
        for entry in entries:
            if entry.get("class") in ("CommandLineTool", "Workflow", "ExpressionTool"):
                return entry
        return entries[0] if entries else {}
    return doc


def _input_is_optional(type_val) -> bool:
    """True if a CWL input type marks the input optional/nullable.

    Optional forms: a 'type?' shorthand, or a union list containing 'null'.
    """
    if isinstance(type_val, str):
        return type_val.endswith("?")
    if isinstance(type_val, list):
        return "null" in type_val
    return False


def _extract_enum_symbols(type_val):
    """Return the list of enum symbols if `type_val` is (or wraps) a CWL enum.

    Handles an inline enum record ({type: enum, symbols: [...]}), an enum nested
    under a `type` key ({type: {type: enum, symbols: [...]}}), and a union list
    ([null, {type: enum, ...}]). Returns None when there is no enum.
    """
    members = type_val if isinstance(type_val, list) else [type_val]
    for member in members:
        if not isinstance(member, dict):
            continue
        if member.get("type") == "enum" and isinstance(member.get("symbols"), list):
            return list(member["symbols"])
        inner = member.get("type")
        if isinstance(inner, (dict, list)):
            nested = _extract_enum_symbols(inner)
            if nested is not None:
                return nested
    return None


def _type_name(type_val):
    """Best-effort short type name for display (e.g. 'enum', 'string', 'int')."""
    if isinstance(type_val, list):
        non_null = [t for t in type_val if t != "null"]
        if len(non_null) == 1:
            return _type_name(non_null[0])
        return "union" if non_null else "null"
    if isinstance(type_val, dict):
        inner = type_val.get("type")
        if inner == "enum":
            return "enum"
        if isinstance(inner, (dict, list)):
            return _type_name(inner)
        return inner
    if isinstance(type_val, str):
        return type_val.rstrip("?")
    return None


def parse_cwl_inputs(cwl_doc: dict) -> dict:
    """Normalise a CWL `inputs:` block (mapping or list form) to:

        {name: {type, enum, doc, default, has_default, optional, required}}

    `enum` is the list of allowed values for enum-typed inputs (else None) and
    `doc` is the input's human-readable description (else None).
    Required = neither optional (nullable / '?' / null-union) nor defaulted.
    """
    inputs_block = (cwl_doc or {}).get("inputs")
    if isinstance(inputs_block, dict):
        items = list(inputs_block.items())
    elif isinstance(inputs_block, list):
        items = [(e.get("id"), e) for e in inputs_block if isinstance(e, dict)]
    else:
        return {}

    result = {}
    for name, spec in items:
        if not name:
            continue
        doc = None
        if isinstance(spec, dict):
            doc = spec.get("doc")
            if spec.get("type") == "enum" and "symbols" in spec:
                # Inline enum type record written directly as the input value.
                type_val = spec
            elif "type" in spec:
                # InputParameter wrapper: the real type is under `type`.
                type_val = spec.get("type")
            else:
                type_val = spec
            has_default = "default" in spec
            default = spec.get("default")
        else:
            type_val = spec
            has_default = False
            default = None
        optional = _input_is_optional(type_val) or has_default
        result[name] = {
            "type": _type_name(type_val),
            "enum": _extract_enum_symbols(type_val),
            "doc": doc,
            "default": default,
            "has_default": has_default,
            "optional": optional,
            "required": not optional,
        }
    return result


def build_input_schema(cwl_doc: dict) -> dict:
    """Parse inputs and flag the ones the executor auto-fills (#127).

    Returns {name: {..parse fields.., autofilled: bool}}.
    """
    parsed = parse_cwl_inputs(cwl_doc)
    for name, spec in parsed.items():
        spec["autofilled"] = name in AUTO_FILLED_INPUTS
    return parsed
