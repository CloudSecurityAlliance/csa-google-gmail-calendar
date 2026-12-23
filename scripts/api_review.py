#!/usr/bin/env python3
"""Review a vendor's API documents: for the first time, or for what changed since last time.

    api_review.py add FILE KIND URL [--notes-url FEED]   first review: pin and record it
                 ... --pinned-on DATE                ... or adopt a file already in specs/
    api_review.py inventory FILE                         every operation, as CSV
    api_review.py check [--issue]                        compare every pin with the live document
    api_review.py update --reviewed CODE                 re-pin exactly what `check` described

KIND is `openapi` or `discovery` (Google). Settings and pins are in `specs/sources.json`.

Exit codes: 0 nothing changed; 10 something changed and every check finished; 2 something could
not be checked, whether or not anything else changed. A crash is Python's own 1, so it can't be
mistaken for either. A document that cannot be fetched, read or believed is named in the report
and is never counted as "no change".

The comparison is by meaning, not bytes. Key order is ignored, and every other difference is
reported, even when no rule here knows what it means. Wording is reported too, because vendors put
real limits only in a description: it counts as a change where our code uses the thing described,
and is only counted elsewhere.

This file is copied into each repository that uses it, so that a repository's scheduled check
depends on nothing outside it. Don't edit a copy: change the original, raise VERSION, copy again.
"""
from __future__ import annotations

import argparse
import ast
import csv
import datetime
import functools
import hashlib
import html
import json
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any
from xml.etree import ElementTree

VERSION = "1.0.0"
BEGIN, END = "<!-- api-review: generated, do not edit -->", "<!-- /api-review -->"
MARKER = "<!-- api-review fingerprint:"
LABEL = "upstream-drift"
ISSUE_LIMIT = 60_000            # GitHub refuses a body over 65,536 characters
MAX_BYTES = 50_000_000
CHANGED = 10
RESERVED = {"sources.json", "provenance.md"}
HTTP_METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")
# Labels with no effect on a caller. Everything else that no rule below handles is still reported.
LABELS = {"operationId", "tags", "parameterOrder", "flatPath", "etag", "id", "readOnly", "enumDeprecated"}
DOCUMENT_LABELS = {"info", "tags", "openapi", "revision", "etag", "id", "name", "version", "canonicalName", "icons",
                   "documentationLink", "ownerName", "ownerDomain", "labels", "version_module", "kind",
                   "discoveryVersion"}
PROSE = {"description", "summary", "title", "example", "examples", "externalDocs", "enumDescriptions",
         "x-codeSamples", "markdownDescription"}
NAME_MAPS = {"properties", "patternProperties", "parameters", "schemas", "$defs", "definitions", "dependentSchemas",
             "responses", "headers", "callbacks", "links", "variables", "securitySchemes", "scopes", "encoding",
             "content", "pathItems", "requestBodies", "mapping", "methods", "resources", "paths", "webhooks"}
WORDS = ("summary", "description", "markdownDescription", "enumDescriptions")      # prose that can state a rule
LITERALS = {"const", "enum", "default"}         # their contents are data, whatever the keys are called


class CannotCheck(Exception):
    """We learned nothing about this source. Not a finding, and not a pass."""


@dataclass(frozen=True)
class Change:
    kind: str                   # op+ op- op~ schema+ schema- schema~
    where: str
    text: str
    breaking: bool = False
    ours: bool = False          # reachable from a call our code makes


@dataclass
class Surface:
    ops: dict[str, dict[str, Any]] = field(default_factory=dict)      # match key -> operation
    schemas: dict[str, Any] = field(default_factory=dict)
    rest: dict[str, Any] = field(default_factory=dict)      # endpoints, sign-in schemes: applies to every call
    identity: str = ""
    # (kind, owner, place) -> label, text
    words: dict[tuple[str, str, str], tuple[str, str]] = field(default_factory=dict)


# --- reading documents ---------------------------------------------------------

def today() -> str:
    return datetime.datetime.now(datetime.UTC).date().isoformat()


class _HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        if not newurl.startswith("https://"):
            raise CannotCheck(f"{req.full_url} redirects to a URL that is not https")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url: str) -> bytes:
    if not url.startswith("https://"):
        raise CannotCheck(f"refusing a URL that is not https: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "api-review", "Accept": "*/*"})  # noqa: S310
    last: Exception | None = None
    for attempt in range(3):
        if attempt:
            time.sleep(2 * attempt)
        try:
            with urllib.request.build_opener(_HttpsOnly).open(req, timeout=60) as r:
                body: bytes = r.read(MAX_BYTES + 1)
        except urllib.error.HTTPError as e:
            last = e
            if e.code < 500 and e.code != 429:
                break
        except (OSError, ValueError) as e:
            last = e
        else:
            if len(body) > MAX_BYTES:
                raise CannotCheck(f"{url} is larger than {MAX_BYTES} bytes")
            return body
    raise CannotCheck(f"could not fetch {url}: {last}")


def _yaml(raw: bytes) -> Any:
    """YAML as OpenAPI means it. PyYAML alone reads `on` as true, 010 as 8 and a date as an object."""
    try:
        import yaml
    except ImportError as e:
        raise CannotCheck("reading a YAML document needs PyYAML") from e

    class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):  # type: ignore[misc]
        yaml_implicit_resolvers: dict[str, Any] = {}  # noqa: RUF012 - replaces the parent's
    for tag, pattern, first in (
            ("bool", r"true|True|TRUE|false|False|FALSE", "tTfF"), ("null", r"~|null|Null|NULL|", ["~", "n", "N", ""]),
            ("int", r"[-+]?[0-9]+", "-+0123456789"), ("merge", r"<<", "<"),
            ("float", r"[-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?", "-+.0123456789")):
        Loader.add_implicit_resolver(f"tag:yaml.org,2002:{tag}", re.compile(rf"^(?:{pattern})$"), list(first))
    Loader.add_constructor("tag:yaml.org,2002:int", lambda _l, n: int(n.value))

    def keys(node: Any) -> Any:
        """JSON has only text for keys, and vendors write `200:` without quotes."""
        if isinstance(node, dict):
            out = {k if isinstance(k, str) else json.dumps(k): keys(v) for k, v in node.items()}
            if len(out) != len(node):
                raise CannotCheck("the document has the same key twice")
            return out
        return [keys(v) for v in node] if isinstance(node, list) else node
    try:
        return keys(yaml.load(raw, Loader=Loader))  # noqa: S506  # nosec B506 - a SafeLoader subclass
    except yaml.YAMLError as e:
        raise CannotCheck("the document is not valid YAML") from e


def parse(raw: bytes, name: str) -> Any:
    try:
        return _yaml(raw) if name.endswith((".yaml", ".yml")) else json.loads(raw)
    except (ValueError, TypeError, RecursionError) as e:
        raise CannotCheck(f"{name} is not a valid document") from e


def canonical(doc: Any) -> str:
    """A digest that ignores key order: Google serves the same document in a new order each time."""
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def strip(node: Any, names: bool = False) -> Any:
    """Drop prose. `names` is true where the keys are names chosen by the vendor, not keywords."""
    if not isinstance(node, dict):
        return [strip(v) for v in node] if isinstance(node, list) else node
    out = {}
    for k, v in node.items():
        if not names and k in PROSE:
            continue
        if not names and k in LITERALS:
            out[k] = v
        elif not names and k == "scopes" and isinstance(v, dict):
            out[k] = dict.fromkeys(v, "")       # each value is only a description
        else:
            out[k] = strip(v, not names and k in NAME_MAPS)
    return out


def _same(a: Any, b: Any) -> bool:
    """Equal as JSON. Python alone would say 1 == True."""
    return bool(a == b) and json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def path_key(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path)


def _follow(doc: Any, node: Any) -> Any:
    """The object behind a local `$ref`. One that leads nowhere means we can't read the document."""
    for _ in range(10):
        ref = node.get("$ref") if isinstance(node, dict) else None
        if not isinstance(ref, str):
            return node
        if not ref.startswith("#/"):
            raise CannotCheck(f"the document refers to another document: {ref}")
        node = doc
        for part in ref[2:].split("/"):
            key = urllib.parse.unquote(part).replace("~1", "/").replace("~0", "~")
            if not isinstance(node, dict) or key not in node:
                raise CannotCheck(f"the document refers to something it doesn't contain: {ref}")
            node = node[key]
    raise CannotCheck("the document has a reference that never ends")


def _without(node: Any, keys: Iterable[str]) -> dict[str, Any]:
    skip = {*keys, *LABELS}
    return {k: v for k, v in strip(node).items() if k not in skip}


def _references(node: Any, names: bool = False) -> Iterator[str]:
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "$ref" and isinstance(v, str) and not names:
                yield v
            elif names or k not in LITERALS | PROSE:
                yield from _references(v, not names and k in NAME_MAPS)
    elif isinstance(node, list):
        for v in node:
            yield from _references(v)


def _words(node: Any, place: str, label: str, names: bool = False) -> Iterator[tuple[str, str, str]]:
    """(place, label, text) for every object, with or without a description, so that a field which is
    itself new or gone is not reported a second time as new wording."""
    if isinstance(node, list):
        for n, v in enumerate(node):
            yield from _words(v, f"{place}/{n}", label)
    elif isinstance(node, dict):
        if not names:
            said = [node.get(k) for k in WORDS]
            if isinstance(node.get("enum"), list) and isinstance(node.get("enumDescriptions"), list):
                pairs = zip(node["enum"], node["enumDescriptions"], strict=False)
                said[-1] = sorted(f"{v}: {t}" for v, t in pairs if t)
            text = " ".join(str(t) for v in said for t in (v if isinstance(v, list) else [v]) if t)
            yield place, label, " ".join(text.split())
        for k, v in node.items():
            if names:
                yield from _words(v, f"{place}/{k}", f"{label}.{k}")
            elif k not in LITERALS | PROSE:
                yield from _words(v, f"{place}/{k}", label, k in NAME_MAPS)


def _bodies(content: Any) -> dict[str, Any]:
    return {media: strip((v or {}).get("schema", {})) for media, v in (content or {}).items()}


def _encodings(content: Any) -> dict[str, Any]:
    return {media: rest for media, v in (content or {}).items() if (rest := _without(v or {}, ["schema"]))}


def _openapi(doc: Any) -> Surface:
    version = re.match(r"3\.[01]\b", str(doc.get("openapi", "")))
    if not version:
        raise CannotCheck("only OpenAPI 3.0 and 3.1 documents are supported")
    shared = doc.get("components", {})
    out = Surface(schemas=strip(doc.get("components", {}).get("schemas", {}), names=True),
                  identity=str(doc.get("info", {}).get("title", "")),
                  rest={k: strip(v, k == "webhooks") for k, v in doc.items()
                        if k not in DOCUMENT_LABELS | PROSE | {"paths", "components", "security", "servers"}})
    out.rest["openapi"] = version[0]
    # Parameters, responses, headers and bodies in `components` are read through each operation that uses them.
    read_elsewhere = {"schemas", "parameters", "responses", "headers", "requestBodies", "pathItems", *PROSE}
    out.rest["components"] = {k: strip(v, names=True) for k, v in shared.items() if k not in read_elsewhere}
    for ref in sorted(set(_references(doc))):       # every one must lead somewhere we can compare
        target = _follow(doc, {"$ref": ref})
        if not re.fullmatch(r"#/components/[^/]+/[^/]+", ref):
            out.rest[ref] = strip(target)
    general = {**{k: v for k, v in doc.items() if k not in ("paths", "components", "tags")},
               "components": {k: v for k, v in shared.items() if k not in read_elsewhere}}
    out.words = {("document", "", at): (label, text) for at, label, text in _words(general, "", "the whole API")}
    out.words |= {("schema", n, at): (label, text) for n, node in shared.get("schemas", {}).items()
                  for at, label, text in _words(node, "", n)}
    # A notice about a group of calls, such as one that is going away, may be on their tag alone.
    out.words |= {("tag", t["name"], at): (f"the “{t['name']}” group", text) for t in doc.get("tags", [])
                  for at, _, text in _words(t, "", "")}
    for path, item in doc["paths"].items():
        item = {**_follow(doc, item), **{k: v for k, v in item.items() if k != "$ref"}}
        for method in HTTP_METHODS:
            op = item.get(method)
            if op is None:
                continue
            places = {name: n for n, name in enumerate(re.findall(r"\{([^}]*)\}", path), 1)}
            params = {}
            for p in [*item.get("parameters", []), *op.get("parameters", [])]:
                p = _follow(doc, p)
                # A path placeholder's name is not part of the contract; its position is.
                name = f"path #{places.get(p['name'], p['name'])}" if p["in"] == "path" else f"{p['in']} {p['name']}"
                style = p.get("style", "form" if p["in"] in ("query", "cookie") else "simple")
                params[name] = {"name": p["name"], "required": bool(p.get("required")),
                                "schema": strip(p.get("schema", {})),
                                "rest": {**_without(p, ["in", "name", "required", "schema"]), "style": style,
                                         "explode": p.get("explode", style == "form")}}
            body = _follow(doc, op.get("requestBody", {}))
            responses = {str(c): _follow(doc, r) for c, r in op.get("responses", {}).items()}
            rest = _without(op, ["parameters", "requestBody", "responses", "security", "deprecated"])
            rest["servers"] = strip(op.get("servers") or item.get("servers") or doc.get("servers") or [])
            rest["path"] = _without(item, [*HTTP_METHODS, "parameters", "servers"])
            rest["request"] = _without(body, ["content", "required"])
            rest["responses"] = {c: more for c, r in responses.items() if (more := _without(r, ["content", "headers"]))}
            for what, content in (("requestBody", body), *((f"responses.{c}", r) for c, r in responses.items())):
                if enc := _encodings(content.get("content")):
                    rest[f"{what} encoding"] = enc
            key = f"{method.upper()} {path_key(path)}"
            described = {**{k: v for k, v in op.items() if k not in ("parameters", "tags")}, "requestBody": body,
                         "responses": responses, "parameters": {p["name"]: p for p in (
                             _follow(doc, p) for p in [*item.get("parameters", []), *op.get("parameters", [])])}}
            out.words |= {("op", key, at): (label, text)
                          for at, label, text in _words(described, "", f"{method.upper()} {path}")}
            out.ops[key] = {
                "label": f"{method.upper()} {path}", "call": path_key(path), "method": method.upper(),
                "params": params, "body": _bodies(body.get("content")), "body_required": bool(body.get("required")),
                "responses": {c: _bodies(r.get("content")) for c, r in responses.items()},
                "headers": {c: {n.lower(): strip(_follow(doc, h)) for n, h in r.get("headers", {}).items()}
                            for c, r in responses.items()},
                "auth": [{scheme: frozenset(scopes) for scheme, scopes in alt.items()}
                         for alt in op.get("security", doc.get("security", []))] or [{}],
                "deprecated": bool(op.get("deprecated")), "rest": rest, "tags": op.get("tags", [])}
    return out


def _discovery(doc: Any) -> Surface:
    out = Surface(schemas=strip(doc.get("schemas", {}), names=True), identity=str(doc.get("id", "")),
                  rest={k: strip(v) for k, v in doc.items()
                        if k not in DOCUMENT_LABELS | PROSE | {"schemas", "resources", "methods", "parameters"}})
    common = doc.get("parameters", {})
    general = {k: v for k, v in doc.items() if k not in ("schemas", "resources", "methods")}
    out.words = {("document", "", at): (label, text) for at, label, text in _words(general, "", "the whole API")}
    out.words |= {("schema", n, at): (label, text) for n, node in doc.get("schemas", {}).items()
                  for at, label, text in _words(node, "", n)}

    def walk(node: Any) -> None:
        for m in node.get("methods", {}).values():
            params = {f"{p.get('location')} {n}": {
                "name": n, "required": bool(p.get("required")), "rest": {},
                "schema": {k: v for k, v in strip(p).items() if k not in ("location", "required")}}
                for n, p in {**common, **m.get("parameters", {})}.items()}
            out.words |= {("op", m["id"], at): (label, text) for at, label, text in _words(m, "", m["id"])}
            out.ops[m["id"]] = {
                "label": m["id"], "call": m["id"], "method": m["httpMethod"], "params": params,
                "body": {"json": strip(m["request"])} if "request" in m else {}, "body_required": False,
                "responses": {"200": {"json": strip(m["response"])} if "response" in m else {}}, "headers": {},
                "auth": [{"": frozenset([s])} for s in m.get("scopes", [])] or [{}],
                "deprecated": bool(m.get("deprecated")),
                "rest": _without(m, ["parameters", "request", "response", "scopes", "deprecated"])}
        for child in node.get("resources", {}).values():
            walk(child)
    walk(doc)
    return out


def surface(doc: Any) -> Surface:
    """What a document promises a caller, in one shape for both kinds."""
    try:
        if isinstance(doc, dict) and "discoveryVersion" in doc:
            out = _discovery(doc)
        elif isinstance(doc, dict) and "paths" in doc:
            out = _openapi(doc)
        else:
            raise CannotCheck("this is neither an OpenAPI nor a Google Discovery document")
    except (KeyError, AttributeError, TypeError, RecursionError) as e:
        raise CannotCheck(f"the document has a shape this tool cannot read ({type(e).__name__}: {e})") from e
    if not out.ops:
        raise CannotCheck("the document lists no operations")
    return out


# --- comparing -----------------------------------------------------------------

def _refs(node: Any) -> Iterator[str]:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            yield ref.rsplit("/", 1)[-1]
        for v in node.values():
            yield from _refs(v)
    elif isinstance(node, list):
        for v in node:
            yield from _refs(v)


def _reach(s: Surface, used: set[str]) -> set[str]:
    todo = [r for op in s.ops.values() if op["call"] in used
            for r in _refs([op["params"], op["body"], op["responses"], op["headers"]])]
    seen: set[str] = set()
    while todo:
        name = todo.pop()
        if name not in seen:
            seen.add(name)
            todo.extend(_refs(s.schemas.get(name, {})))
    return seen


def _q(name: Any) -> str:
    """A vendor's string, safe inside a Markdown code span."""
    return "`" + " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", str(name)).replace("`", "'").split()) + "`"


def _type(node: Any) -> str:
    if "$ref" in node:
        ref = str(node["$ref"])
        return ref.rsplit("/", 1)[-1] if ref.startswith("#/") or "/" not in ref else ref
    t = node.get("type", "any")
    return "/".join(map(str, t)) if isinstance(t, list) else str(t)


def _rest(old: Any, new: Any, at: str = "") -> Iterator[tuple[str, bool]]:
    """The fallback: any difference at all, named by where it is."""
    if _same(old, new):
        return
    if isinstance(old, dict) and isinstance(new, dict):
        for k in sorted(old.keys() | new.keys()):
            here = f"{at}.{k}" if at else str(k)
            if k not in new:
                yield f"{_q(here)} removed", True
            elif k not in old:
                yield f"{_q(here)} added", False
            else:
                yield from _rest(old[k], new[k], here)
    else:
        yield f"{_q(at)} changed", True


def _required(node: Any) -> set[str]:
    """Discovery puts `required: true` on a property. JSON Schema puts a list on its parent."""
    value = node.get("required", [])
    if isinstance(value, bool):
        return {""} if value else set()
    return set(value)


def _plain(encoded: str, value: Any) -> str:
    """Text without its quotes, unless it would then read as a number, true, false or null."""
    try:
        json.loads(str(value))
    except ValueError:
        return str(value) if isinstance(value, str) else encoded
    return encoded


def _shape(old: Any, new: Any, at: str = "") -> Iterator[tuple[str, bool]]:
    """Every difference between two schemas, as (text, could it break a caller)."""
    if _same(old, new):
        return
    if not isinstance(old, dict) or not isinstance(new, dict):
        yield f"{_q(at or 'schema')} changed", True
        return
    here = _q(at) if at else "schema"
    if (old.get("$ref"), old.get("type")) != (new.get("$ref"), new.get("type")):
        a_type, b_type = _type(old), _type(new)
        yield (f"{here} type {_q(a_type)} → {_q(b_type)}" if a_type != b_type
               else f"{here} type or reference changed"), True
    a, b = old.get("properties", {}), new.get("properties", {})
    for n in sorted(a.keys() - b.keys()):
        yield f"field {_q(f'{at}.{n}' if at else n)} removed", True
    for n in sorted(b.keys() - a.keys()):
        needed = isinstance(b[n], dict) and b[n].get("required") is True        # how Discovery says it
        yield f"{'required ' if needed else ''}field {_q(f'{at}.{n}' if at else n)} added", needed
    for n in sorted(a.keys() & b.keys()):
        yield from _shape(a[n], b[n], f"{at}.{n}" if at else n)
    ra, rb = _required(old), _required(new)
    for n in sorted(rb - ra):
        yield f"{_q('.'.join(x for x in (at, n) if x))} is now required", True
    for n in sorted(ra - rb):
        yield f"{_q('.'.join(x for x in (at, n) if x))} may now be absent", True
    ea, eb = ({json.dumps(v, sort_keys=True): v for v in x.get("enum") or []} for x in (old, new))
    if ea and not eb:
        yield f"{here} no longer has a fixed list of values", False
    elif eb and not ea:
        yield f"{here} now has a fixed list of values", True
    else:
        yield from ((f"{here} value {_q(_plain(k, v))} removed", True) for k, v in ea.items() if k not in eb)
        yield from ((f"{here} value {_q(_plain(k, v))} added", False) for k, v in eb.items() if k not in ea)
    if "items" in old and "items" in new:
        yield from _shape(old["items"], new["items"], f"{at}[]")
    handled = {"properties", "required", "enum", "type", "$ref"}
    if "items" in old and "items" in new:
        handled.add("items")
    for k in sorted((old.keys() | new.keys()) - handled):
        if k == "readOnly" and bool(old.get(k)) != bool(new.get(k)):
            yield f"{here} is {'now' if new.get(k) else 'no longer'} read-only", bool(new.get(k))
        elif k not in old or k not in new or not _same(old[k], new[k]):
            yield f"{here} {_q(k)} changed", k not in LABELS


def _way_in(alt: dict[str, frozenset[str]]) -> str:
    if set(alt) == {""}:
        return f"permission {_q(', '.join(sorted(alt[''])))}"
    text = " and ".join(f"{k} ({', '.join(sorted(v))})" if v else k for k, v in sorted(alt.items()))
    return f"sign-in with {_q(text)}" if text else "no sign-in"


def _sign_in(old: list[dict[str, frozenset[str]]], new: list[dict[str, frozenset[str]]]) -> Iterator[tuple[str, bool]]:
    """Each entry is one sufficient way in. What a caller holds must still satisfy one of them."""
    def enough(held: dict[str, frozenset[str]], ways: list[dict[str, frozenset[str]]]) -> bool:
        return any(all(k in held and scopes <= held[k] for k, scopes in way.items()) for way in ways)
    for a in old:
        if not enough(a, new):
            yield f"{_way_in(a)} no longer accepted", True
    for b in new:
        if not enough(b, old):
            yield f"{_way_in(b)} now accepted", False
        elif b not in old and not all(enough(a, new) for a in old):
            yield f"{_way_in(b)} is now needed", True


def _operation(a: dict[str, Any], b: dict[str, Any]) -> Iterator[tuple[str, bool]]:
    pa, pb = a["params"], b["params"]
    for n in sorted(pa.keys() - pb.keys()):
        yield f"parameter {_q(n.split(' ', 1)[1])} removed", True
    for n in sorted(pb.keys() - pa.keys()):
        req = pb[n]["required"]
        yield f"{'required ' if req else ''}parameter {_q(n.split(' ', 1)[1])} added", req
    for n in sorted(pa.keys() & pb.keys()):
        name = n.split(" ", 1)[1]
        if pa[n]["required"] != pb[n]["required"]:
            yield (f"parameter {_q(name)} is {'now' if pb[n]['required'] else 'no longer'} required",
                   pb[n]["required"])
        yield from ((f"parameter {t}", br) for t, br in _shape(pa[n]["schema"], pb[n]["schema"], name))
        yield from ((f"parameter {t}", True) for t, _ in _rest(pa[n]["rest"], pb[n]["rest"], name))
    yield from _media("request", a["body"], b["body"])
    if a["body_required"] != b["body_required"]:
        yield f"request body is {'now' if b['body_required'] else 'no longer'} required", b["body_required"]
    ra, rb = a["responses"], b["responses"]
    for c in sorted(ra.keys() - rb.keys()):
        yield f"{'success' if c.startswith('2') else 'error'} response {_q(c)} removed", c.startswith("2")
    for c in sorted(rb.keys() - ra.keys()):
        yield f"{'success' if c.startswith('2') else 'error'} response {_q(c)} added", False
    for c in sorted(ra.keys() & rb.keys()):
        yield from _media(f"response {_q(c)}", ra[c], rb[c])
        yield from _rest(a["headers"].get(c, {}), b["headers"].get(c, {}), f"response {c} header")
    yield from _sign_in(a["auth"], b["auth"])
    if a["method"] != b["method"]:
        yield f"HTTP method {_q(a['method'])} → {_q(b['method'])}", True
    if a["deprecated"] != b["deprecated"]:
        yield ("now deprecated" if b["deprecated"] else "no longer deprecated"), b["deprecated"]
    yield from _rest(a["rest"], b["rest"])


def _media(what: str, a: dict[str, Any], b: dict[str, Any]) -> Iterator[tuple[str, bool]]:
    if a.keys() != b.keys():
        # Said without the status code, so that a relabelling everywhere groups to one line.
        yield (f"{what.split()[0]} type {_q(', '.join(sorted(a)) or 'none')} → {_q(', '.join(sorted(b)) or 'none')}",
               bool(a.keys() - b.keys()))
        if len(a) == len(b) == 1:       # one type renamed: the shape under it may have moved too
            yield from ((f"{what} {t}", br) for t, br in _shape(*a.values(), *b.values()))
    for m in sorted(a.keys() & b.keys()):
        yield from ((f"{what} {t}", br) for t, br in _shape(a[m], b[m]))


def diff(old: Surface, new: Surface, used: set[str]) -> list[Change]:
    """All changes, those that could break something first."""
    out = [Change("document", "every operation", t, br, bool(used)) for t, br in _rest(old.rest, new.rest)]
    for k in sorted(old.ops.keys() - new.ops.keys()):
        out.append(Change("op-", old.ops[k]["label"], "operation removed", True, old.ops[k]["call"] in used))
    for k in sorted(new.ops.keys() - old.ops.keys()):
        out.append(Change("op+", new.ops[k]["label"], "operation added"))
    for k in sorted(old.ops.keys() & new.ops.keys()):
        out += [Change("op~", new.ops[k]["label"], t, br, new.ops[k]["call"] in used)
                for t, br in _operation(old.ops[k], new.ops[k])]
    reach = _reach(old, used) | _reach(new, used)
    for n in sorted(old.schemas.keys() - new.schemas.keys()):
        out.append(Change("schema-", n, "schema removed", True, n in reach))
    for n in sorted(new.schemas.keys() - old.schemas.keys()):
        out.append(Change("schema+", n, "schema added", False, n in reach))
    for n in sorted(old.schemas.keys() & new.schemas.keys()):
        out += [Change("schema~", n, t, br, n in reach) for t, br in _shape(old.schemas[n], new.schemas[n])]
    return sorted(dict.fromkeys(out), key=lambda c: not c.breaking)


@dataclass(frozen=True)
class Reworded:
    where: str
    old: str
    new: str
    ours: bool


def _changed_words(old: str, new: str) -> tuple[str, str]:
    """The part of each text that differs, without the words they share at either end."""
    a, b = old.split(), new.split()
    start = 0
    while start < min(len(a), len(b)) and a[start] == b[start]:
        start += 1
    end = 0
    while end < min(len(a), len(b)) - start and a[-1 - end] == b[-1 - end]:
        end += 1
    return " ".join(a[start:len(a) - end]), " ".join(b[start:len(b) - end])


def wording(old: Surface, new: Surface, used: set[str]) -> list[Reworded]:
    reach = _reach(old, used) | _reach(new, used)
    groups = {t for op in new.ops.values() if op["call"] in used for t in op.get("tags", [])}
    out = []
    tags = {k for k in old.words.keys() ^ new.words.keys() if k[0] == "tag"}     # a tag need not be described at all
    for key in sorted(old.words.keys() & new.words.keys() | tags):
        label = (new.words.get(key) or old.words[key])[0]
        before, after = (s.words.get(key, ("", ""))[1] for s in (old, new))
        if before != after:
            kind, owner, _ = key
            ours = {"document": bool(used), "schema": owner in reach, "tag": owner in groups,
                    "op": kind == "op" and new.ops[owner]["call"] in used}
            out.append(Reworded(label, *_changed_words(before, after), ours[kind]))
    return list(dict.fromkeys(out))


def _strings(source: str) -> Iterator[str]:
    """Every string in Python source, with each f-string expression as `{}`."""
    try:
        tree = ast.parse(source)
    except SyntaxError:             # written for another Python version: read it as text
        yield from re.findall(r"""["']([^"'\n]*)["']""", source)
        return
    pieces = {id(v) for node in ast.walk(tree) if isinstance(node, ast.JoinedStr) for v in node.values}
    for node in ast.walk(tree):
        if id(node) in pieces:      # already part of its f-string
            continue
        if isinstance(node, ast.JoinedStr):
            yield "".join(str(v.value) if isinstance(v, ast.Constant) else "{}" for v in node.values)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value


def used_in_code(roots: Iterable[pathlib.Path], calls: Iterable[str]) -> set[str]:
    """The operations our code appears to call, found by reading its source.

    REST: a path in a string. Google: `.documents().batchUpdate`. This is a sorting aid. A call
    built at run time is missed, so a change not marked as ours is still listed.
    """
    sources = [p.read_text(encoding="utf-8", errors="replace") for r in roots for p in sorted(r.rglob("*.py"))]
    # A path may follow a host, or a variable holding one.
    found = (re.match(r"(?:https?://[^/\s]+|\{\})?(/.*)", t, re.DOTALL) for src in sources for t in _strings(src))
    paths = {path_key(m[1]).split("?")[0].removesuffix(".json").rstrip("/") for m in found if m}
    text = "\n".join(sources)
    out = set()
    for call in calls:
        if call.startswith("/"):
            hit = call.removesuffix(".json").rstrip("/") in paths
        else:
            *resources, method = call.split(".")[1:]
            resource = rf"\.{re.escape(resources[-1])}\(\)" if resources else ""
            use = rf"\.{re.escape(method)}\b"
            # `x.comments()` kept in a variable or a helper: any later `.list` may belong to it.
            kept = resource and re.search(rf"{resource}(?!\s*\.)", text)
            hit = re.search(use if kept else rf"{resource}\s*{use}", text) is not None
        if hit:
            out.add(call)
    return out


# --- one source ----------------------------------------------------------------

@dataclass
class Result:
    source: dict[str, Any]
    changes: list[Change] = field(default_factory=list)
    words: list[Reworded] = field(default_factory=list)
    notes: list[tuple[str, str, str]] = field(default_factory=list)       # date, link, text
    claims: list[dict[str, str]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    used: int = 0
    doubt: bool = False         # it was read and compared, but a person must say it is right
    raw: bytes = b""
    doc: Any = None
    feed: list[tuple[str, str, str]] = field(default_factory=list)

    @property
    def moved(self) -> bool:
        return bool(self.changes or self.notes or self.claims or any(w.ours for w in self.words))


def read_notes(raw: bytes) -> list[tuple[str, str, str]]:
    """Entries of an Atom feed, newest first, as (date, link, plain text)."""
    if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:
        raise CannotCheck("the release notes feed declares entities, which this tool refuses")
    try:
        root = ElementTree.fromstring(raw)  # noqa: S314  # nosec B314 - entity declarations are refused above
    except ElementTree.ParseError as e:
        raise CannotCheck("the release notes feed is not valid XML") from e
    ns = "{http://www.w3.org/2005/Atom}"
    out = []
    for entry in root.iter(f"{ns}entry"):
        link = entry.find(f"{ns}link")
        text = html.unescape(re.sub(r"<[^>]+>", " ", entry.findtext(f"{ns}content")
                                                  or entry.findtext(f"{ns}title") or ""))
        out.append(((entry.findtext(f"{ns}updated") or "")[:10], link.get("href", "") if link is not None else "",
                    " ".join(text.split())))
    if not out:
        raise CannotCheck("the release notes feed has no entries")
    latest = (datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=2)).date()
    try:
        usable = all(datetime.date.fromisoformat(date) <= latest for date, _, _ in out)
    except ValueError:
        usable = False
    if not usable:              # a false date could hide every later entry
        raise CannotCheck("the release notes feed has an entry without a usable date")
    return sorted(out, reverse=True)


def _note_id(note: tuple[str, str, str]) -> str:
    return hashlib.sha256("\n".join(note).encode()).hexdigest()[:12]


def _names(s: Surface) -> str:
    """Every operation, schema and field name in a document, for testing a claim against."""
    def fields(node: Any, at: str) -> Iterator[str]:
        if isinstance(node, list):
            for v in node:
                yield from fields(v, at)
        elif isinstance(node, dict):
            for k, v in node.items():
                if k in NAME_MAPS and isinstance(v, dict):
                    for n, child in v.items():
                        here = f"{at}.{n}" if k == "properties" else at
                        yield from [here, *fields(child, here)]
                elif k not in LITERALS:
                    yield from fields(v, at)
    names = list(s.schemas)
    for op in s.ops.values():
        names.append(op["label"])
        for p in op["params"].values():
            here = f"{op['label']} {p['name']}"
            names += [here, *fields(p["schema"], here)]
        for content in (op["body"], *op["responses"].values()):
            for schema in content.values():
                names += fields(schema, op["label"])
    for n, schema in s.schemas.items():
        names += fields(schema, n)
    return "\n".join(names)


def review_all(root: pathlib.Path, cfg: dict[str, Any], sources: list[dict[str, Any]]) -> list[Result]:
    with ThreadPoolExecutor(max_workers=4) as pool:         # mostly waiting on the vendors
        return list(pool.map(lambda s: review(root, cfg, s), sources))


def review(root: pathlib.Path, cfg: dict[str, Any], src: dict[str, Any]) -> Result:
    res = Result(src)
    try:
        local = (root / "specs" / src["file"]).read_bytes()
        pinned = parse(local, src["file"])
        if hashlib.sha256(local).hexdigest() != src["sha256"] or canonical(pinned) != src["canonical_sha256"]:
            raise CannotCheck(f"specs/{src['file']} does not match its recorded digest, so it is not the "
                              "document that was reviewed")
        res.raw = fetch(src["url"])
        res.doc = parse(res.raw, src["file"])
        old, new = surface(pinned), surface(res.doc)
        if ("discoveryVersion" in res.doc) != (src["kind"] == "discovery"):
            raise CannotCheck(f"the live document is not a {src['kind']} document")
        if old.identity != new.identity:
            res.problems.append(f'the live document calls itself "{new.identity}" and the pin "{old.identity}"')
        if len(new.ops) <= len(old.ops) / 2:
            res.problems.append(f"the live document has {len(new.ops)} operations and the pin has {len(old.ops)}")
        res.doubt = bool(res.problems)
        calls = {op["call"] for s in (old, new) for op in s.ops.values()}
        used = used_in_code([root / c for c in cfg.get("code", ["src"])], calls)
        res.used = len(used)
        res.changes = diff(old, new, used)
        res.words = wording(old, new, used)
        names = _names(new)
        res.claims = [c for c in cfg.get("claims", [])
                      if c["source"] == src["file"] and re.search(c["false_if"], names, re.MULTILINE)]
    except (CannotCheck, OSError, KeyError, TypeError, AttributeError, RecursionError, re.error) as e:
        res.doubt = False
        res.problems.append(f"{type(e).__name__}: {e}" if not isinstance(e, CannotCheck) else str(e))
    if src.get("notes_url"):
        try:
            res.feed = read_notes(fetch(src["notes_url"]))
            # Entries are added and corrected behind the newest one, so after a first review it is
            # the entries we have seen that count, not a date.
            seen = src.get("notes_seen")
            res.notes = [n for n in res.feed if (n[0] >= src["checked"] if seen is None else _note_id(n) not in seen)]
        except CannotCheck as e:
            res.doubt = False
            res.problems.append(str(e))
    return res


# --- reporting -----------------------------------------------------------------

def _link(url: str, src: dict[str, Any]) -> str:
    """A release note's link, kept only if it is plain and stays on the host its feed came from."""
    host = re.escape(urllib.parse.urlsplit(src["notes_url"]).hostname or "")
    return f" {url}" if re.fullmatch(rf"https://{host}/[\w./#?=&%+-]*", url) else ""


def _group(changes: list[Change], cap: int) -> Iterator[str]:
    """One line per place, or one line for the same change made in many places."""
    counts = Counter(c.text for c in changes)
    lines: list[str] = []
    for t, n in counts.most_common():
        if n > 5:
            places = "" if cap < sys.maxsize else ": " + ", ".join(_q(c.where) for c in changes if c.text == t)
            lines.append(f"- {t}: {n} places{places}")
    by_place: dict[str, list[str]] = {}
    for c in changes:
        if counts[c.text] <= 5:
            by_place.setdefault(c.where, []).append(c.text)
    lines += [f"- {_q(w)}: {'; '.join(t)}" for w, t in by_place.items()]
    yield from lines[:cap]
    if len(lines) > cap:
        yield f"- … and {len(lines) - cap} more lines. Run `check --all` to list them."


def _rewordings(words: list[Reworded], cap: int) -> Iterator[str]:
    """The words that changed. The same change in many places is one line."""
    def short(text: str) -> str:
        return _q((text[:240] + "…" if len(text) > 240 else text) or "(nothing)")
    places: dict[tuple[str, str], list[str]] = {}
    for w in words:
        places.setdefault((w.old, w.new), []).append(w.where)
    def where(at: list[str]) -> str:
        if cap == sys.maxsize:
            return ", ".join(map(_q, at))
        return _q(at[0]) + (f" and {len(at) - 1} more" if len(at) > 1 else "")
    lines = [f"- {where(at)}: {short(old)} → {short(new)}"
             for (old, new), at in places.items()]
    yield from lines[:cap]
    if len(lines) > cap:
        yield f"- … and {len(lines) - cap} more lines. Run `check --all` to list them."


def report(results: list[Result], cap: int | None = 40) -> str:
    n = cap or sys.maxsize
    out: list[str] = []
    for r in results:
        out += [f"## {r.source['file']}", ""]
        out += [f"**COULD NOT CHECK:** {_q(p)}" for p in r.problems]
        if r.doubt:
            out.append("That may be a broken document, or a real change. Read what follows before accepting it.")
        ours, others = [w for w in r.words if w.ours], [w for w in r.words if not w.ours]
        elsewhere = (f"The wording changed in {len(others)} place{'s' * (len(others) != 1)} "
                     "our code doesn't appear to use." if others else "")
        listed = list(_rewordings(others, n)) if cap is None else []
        if not r.moved:
            if not r.problems:
                out += [f"No change to the contract. {elsewhere}" if others else "No change.", *listed]
            out.append("")
            continue
        kinds = Counter(c.kind for c in r.changes)
        out.append(f"{kinds['op+']} operations added, {kinds['op-']} removed, "
                   f"{len({c.where for c in r.changes if c.kind == 'op~'})} changed. "
                   f"{len({c.where for c in r.changes if c.kind.startswith('schema')})} schemas touched. "
                   f"Our code appears to use {r.used} calls or paths.")
        for title, group in (
            ("Could break our code", [c for c in r.changes if c.breaking and c.ours]),
            ("New operations", [c for c in r.changes if c.kind == "op+"]),
            ("Other changes in what our code uses", [c for c in r.changes if c.ours and not c.breaking]),
            ("Could break other callers", [c for c in r.changes if c.breaking and not c.ours]),
            ("Everything else", [c for c in r.changes if not c.breaking and not c.ours and c.kind != "op+"])):
            if title == "Other changes in what our code uses" and ours:
                out += ["", f"### New wording in what our code uses ({len(ours)})", "", *_rewordings(ours, n)]
            if group:
                out += ["", f"### {title} ({len(group)})", ""]
                out += [f"- {_q(c.where)}" for c in group][:n] if title == "New operations" else _group(group, n)
                if title == "New operations" and len(group) > n:
                    out.append(f"- … and {len(group) - n} more. Run `check --all` to list them.")
        if others:
            out += ["", elsewhere, *listed]
        if r.claims:
            out += ["", "### Our own statements that look out of date", ""]
            out += [f"- “{c['claim']}” ({c['where']})" for c in r.claims]
        if r.notes:
            out += ["", f"### Release notes since the last review ({len(r.notes)})", ""]
            out += [f"- {d}: {_q(t[:300] + ('…' if len(t) > 300 else ''))}{_link(link, r.source)}"
                    for d, link, t in r.notes[:n]]
            if len(r.notes) > n:
                out.append(f"- … and {len(r.notes) - n} more.")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def review_code(results: list[Result]) -> str:
    """Names exactly what a report compared, so that `update` can't pin anything else."""
    seen = [[r.source["file"], r.source["url"], r.source["canonical_sha256"], r.source.get("notes_seen"),
             canonical(r.doc), [_note_id(n) for n in r.feed]] for r in results]
    return hashlib.sha256(json.dumps(seen).encode()).hexdigest()[:12]


def reworded(results: list[Result]) -> bool:
    return any(canonical(r.doc) != r.source["canonical_sha256"] for r in results)


def exit_code(results: list[Result]) -> int:
    if any(r.problems for r in results):
        return 2
    return CHANGED if any(r.moved for r in results) else 0


# --- the rolling issue ---------------------------------------------------------

def _gh(*args: str, body: str | None = None, cwd: pathlib.Path | None = None) -> str:
    extra = ["--body-file", "-"] if body is not None else []
    return subprocess.run(["gh", *args, *extra], input=body, capture_output=True, text=True,  # noqa: S603, S607  # nosec
                          check=True, timeout=120, cwd=cwd).stdout


def issue_body(text: str, fingerprint: str) -> str:
    if len(text) > ISSUE_LIMIT:
        text = text[:ISSUE_LIMIT].rsplit("\n", 1)[0] + (
            "\n\n**This report was cut to fit.** Run the check for the rest.\n")
    return ("The vendor's API documents have moved since our last review. A scheduled check keeps this one issue "
            "up to date, and closes it when the pins match again.\n\nTo work it: run "
            "`python scripts/api_review.py check`, read the report, run the `update` command it ends with, then "
            f"regenerate whatever is derived from `specs/` in the same change.\n\n{text}\n{MARKER} {fingerprint} -->\n")


def sync_issue(gh: Callable[..., str], moved: bool, complete: bool, text: str, fingerprint: str) -> None:
    """Keep one open issue that says what `check` says now."""
    if not moved and not complete:
        return                  # we learned nothing, so the issue stays as it is
    # Only people with triage rights can set the label, so a stranger's issue is never picked up.
    found = json.loads(gh("issue", "list", "--state", "open", "--label", LABEL, "--limit", "1000",
                          "--json", "number,body"))
    def text_of(i: dict[str, Any]) -> str:
        return str(i["body"]).replace("\r\n", "\n").rstrip()
    # The marker must be the last line, so an issue that quotes a report is left alone.
    mine = sorted((i for i in found if text_of(i).rsplit("\n", 1)[-1].startswith(MARKER)), key=lambda i: i["number"])
    for extra in mine[1:] if moved else mine:
        gh("issue", "close", str(extra["number"]), "--comment", f"#{mine[0]['number']} carries this report." if moved
           else "The live documents match the pins in `specs/` again.")
    if not moved:
        return
    body = issue_body(text, fingerprint)
    if not mine:
        gh("issue", "create", "--title", "Vendor API changes to review", "--label", LABEL, body=body)
    elif text_of(mine[0]) != body.rstrip():
        gh("issue", "edit", str(mine[0]["number"]), body=body)
        if text_of(mine[0]).rsplit("\n", 1)[-1] != body.rstrip().rsplit("\n", 1)[-1]:
            gh("issue", "comment", str(mine[0]["number"]), body="The findings changed. The report above is current.")


# --- commands ------------------------------------------------------------------

def _config(root: pathlib.Path) -> dict[str, Any]:
    path = root / "specs" / "sources.json"
    if not path.exists():
        return {"code": ["src"], "claims": [], "sources": []}
    found: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return found


def _record(src: dict[str, Any], raw: bytes, doc: Any, feed: list[tuple[str, str, str]],
            date: str | None = None) -> None:
    s = surface(doc)
    src.update(checked=date or today(), sha256=hashlib.sha256(raw).hexdigest(), canonical_sha256=canonical(doc),
               bytes=len(raw), operations=len(s.ops), schemas=len(s.schemas))
    version = doc.get("revision") or doc.get("info", {}).get("version")
    if version:
        src["version"] = str(version)
    if feed:
        src["notes_seen"] = [_note_id(n) for n in feed]


def _save(root: pathlib.Path, cfg: dict[str, Any], pins: dict[str, bytes]) -> None:
    """Write the pins and what describes them. Everything is prepared before anything is replaced."""
    specs = root / "specs"
    rows = ["| File | Version | Operations | Schemas | Reviewed (UTC) | Source |", "|---|---|---:|---:|---|---|"]
    rows += [f"| `{s['file']}` | {s.get('version', '')} | {s['operations']} | {s['schemas']} | {s['checked']} "
             f"| {s['url']} |" for s in cfg["sources"]]
    digests = [f"{s['sha256']}  {s['file']}" for s in cfg["sources"]]
    same = [f"{s['canonical_sha256']}  {s['file']}" for s in cfg["sources"]]
    block = "\n".join([BEGIN, *rows, "", "SHA-256 of the exact bytes here:", "", "```", *digests, "```", "",
                       "SHA-256 ignoring key order, which is the one that shows a real change:", "", "```", *same,
                       "```", END])
    prov = specs / "PROVENANCE.md"
    text = (prov.read_text(encoding="utf-8") if prov.exists()
            else f"# Where the API documents came from\n\n{BEGIN}{END}\n")
    if BEGIN not in text:
        text = text.rstrip() + f"\n\n## Current pins\n\n{BEGIN}{END}\n"
    if text.count(BEGIN) != 1 or text.count(END) != 1 or text.index(BEGIN) > text.index(END):
        raise CannotCheck("specs/PROVENANCE.md has a damaged api-review block. Nothing was written")
    head, rest = text.split(BEGIN, 1)
    files = {**pins, "PROVENANCE.md": (head + block + rest.split(END, 1)[1]).encode(),
             "sources.json": (json.dumps(cfg, indent=2, ensure_ascii=False) + "\n").encode()}
    specs.mkdir(exist_ok=True)
    before = {name: (specs / name).read_bytes() if (specs / name).exists() else None for name in files}
    staging = pathlib.Path(tempfile.mkdtemp(prefix=".api-review-", dir=specs))
    try:
        for name, data in files.items():
            (staging / name).write_bytes(data)
        try:
            for name in files:
                (staging / name).replace(specs / name)
        except BaseException:           # Ctrl-C too: half a new set is worse than the old one
            for name, was in before.items():
                if was is None:
                    (specs / name).unlink(missing_ok=True)
                else:
                    (specs / name).write_bytes(was)
            raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def add(root: pathlib.Path, file: str, url: str, kind: str, notes_url: str | None, pinned_on: str | None) -> int:
    cfg = _config(root)
    path = root / "specs" / file
    if file.lower() in RESERVED or not re.fullmatch(r"\w[\w.-]*", file):
        print(f"specs/{file} can't be used for a pin. Choose another name.", file=sys.stderr)
        return 2
    if any(s["file"] == file for s in cfg["sources"]):
        print(f"specs/{file} is already recorded. Use `check`, then `update`.", file=sys.stderr)
        return 2
    if path.exists() and not pinned_on:
        print(f"specs/{file} exists. Say when it was fetched with --pinned-on, so that changes since then show.",
              file=sys.stderr)
        return 2
    raw = path.read_bytes() if pinned_on else fetch(url)
    doc = parse(raw, file)
    if ("discoveryVersion" in doc) != (kind == "discovery"):
        raise CannotCheck(f"{url} is not a {kind} document")
    src: dict[str, Any] = {"file": file, "kind": kind, "url": url}
    if notes_url:
        src["notes_url"] = notes_url
    _record(src, raw, doc, read_notes(fetch(notes_url)) if notes_url and not pinned_on else [], pinned_on)
    cfg["sources"].append(src)
    _save(root, cfg, {file: raw})
    s = surface(doc)
    effects = Counter(_effect(op) for op in s.ops.values())
    print(f"Pinned specs/{file}: {len(s.ops)} operations "
          f"({', '.join(f'{n} {e}' for e, n in sorted(effects.items()))}), "
          f"{len(s.schemas)} schemas. `inventory {file}` lists them.")
    return 0


def _effect(op: dict[str, Any]) -> str:
    """What the HTTP method suggests. A POST can still be a read, so this is a first sort only."""
    return {"GET": "read", "HEAD": "read", "OPTIONS": "read", "DELETE": "delete"}.get(op["method"], "write")


def inventory(root: pathlib.Path, file: str) -> int:
    s = surface(parse((root / "specs" / file).read_bytes(), file))
    used = used_in_code([root / c for c in _config(root).get("code", ["src"])], {o["call"] for o in s.ops.values()})
    out = csv.writer(sys.stdout, lineterminator="\n")
    out.writerow(["operation", "effect", "in_our_code", "paging", "deprecated", "sign_in", "permissions"])
    for op in sorted(s.ops.values(), key=lambda o: o["label"].split(" ")[::-1]):
        names = [q["name"] for q in op["params"].values()]
        out.writerow([op["label"], _effect(op), "yes" if op["call"] in used else "",
                      " ".join(sorted(n for n in names if re.search(r"page|cursor|offset|^limit$", n, re.IGNORECASE))),
                      "yes" if op["deprecated"] else "",
                      " ".join(sorted({scheme or "oauth2" for alt in op["auth"]
                                       for scheme, scopes in alt.items() if scheme or scopes})),
                      " ".join(sorted({s for alt in op["auth"] for v in alt.values() for s in v} | {
                          str(s) for k, v in op["rest"].items() if re.fullmatch(r"x-.*scopes?", k)
                          for s in (v if isinstance(v, list) else [v])}))])
    return 0


def check(root: pathlib.Path, show_all: bool, issue: bool) -> int:
    cfg = _config(root)
    if not cfg["sources"]:
        raise CannotCheck("specs/sources.json lists no sources")
    results = review_all(root, cfg, cfg["sources"])
    moved, text = any(r.moved or r.doubt for r in results), report(results, None if show_all else 40)
    readable = all(r.doc is not None and (r.doubt or not r.problems) for r in results)
    def ending(command: str) -> str:
        if not readable or not (moved or reworded(results)):
            return ""
        return (f"\nTo re-pin exactly what this describes, once you have read it: "
                f"`{command} update --reviewed {review_code(results)}`\n")
    in_repo = "python scripts/api_review.py"
    here = f"python {shlex.quote(str(pathlib.Path(__file__).resolve()))} --root {shlex.quote(str(root.resolve()))}"
    installed = root / "scripts" / "api_review.py"
    at_home = root == pathlib.Path() and installed.exists() and installed.samefile(__file__)
    print(text + ending(in_repo if at_home else here))
    text += ending(in_repo)             # an issue is read by someone else, on another machine
    if issue:
        sync_issue(functools.partial(_gh, cwd=root.resolve()), moved, not any(r.problems for r in results), text,
                   hashlib.sha256(json.dumps([[r.source["file"], sorted(map(repr, r.changes)),
                                               [repr(w) for w in r.words if w.ours], r.notes, r.claims, r.problems]
                                              for r in results], sort_keys=True).encode()).hexdigest()[:16])
    return exit_code(results)


def update(root: pathlib.Path, reviewed: str | None) -> int:
    cfg = _config(root)
    if not cfg["sources"]:
        raise CannotCheck("specs/sources.json lists no sources")
    results = review_all(root, cfg, cfg["sources"])
    failed = [r for r in results if r.problems and not r.doubt]
    if failed:                  # all or nothing: generated files must not mix old and new pins
        print(report(failed))
        return 2
    if (exit_code(results) or reworded(results) or reviewed) and reviewed != review_code(results):
        print("COULD NOT UPDATE: the vendor's documents are not the ones you reviewed. Run `check`, read the report, "
              "then run the command it ends with.")
        return 2
    pins = {}
    for r in results:
        name = r.source["file"]
        raw = r.raw if canonical(r.doc) != r.source["canonical_sha256"] else (root / "specs" / name).read_bytes()
        pins[name] = raw
        _record(r.source, raw, r.doc, r.feed)
    _save(root, cfg, pins)
    print(f"Pinned {len(pins)} documents, reviewed {today()}. Now regenerate whatever is derived from specs/.")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Review a vendor's API documents, first time or update.")
    p.add_argument("--version", action="version", version=f"api_review {VERSION}")
    p.add_argument("--root", type=pathlib.Path, default=pathlib.Path(), help="the repository (default: here)")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="first review: pin a document")
    a.add_argument("file")
    a.add_argument("kind", choices=("openapi", "discovery"))
    a.add_argument("url")
    a.add_argument("--notes-url")
    a.add_argument("--pinned-on", metavar="DATE", help="adopt a file already in specs/, fetched on this date",
                   type=lambda s: datetime.date.fromisoformat(s).isoformat())
    sub.add_parser("inventory", help="list every operation as CSV").add_argument("file")
    c = sub.add_parser("check", help="compare every pin with the live document")
    c.add_argument("--all", action="store_true", help="don't shorten long lists")
    c.add_argument("--issue", action="store_true", help="keep one GitHub issue up to date (needs gh)")
    u = sub.add_parser("update", help="re-pin what `check` described")
    u.add_argument("--reviewed", metavar="CODE", help="the code at the end of the report you read")
    o = p.parse_args(argv)
    try:
        if o.cmd == "add":
            return add(o.root, o.file, o.url, o.kind, o.notes_url, o.pinned_on)
        if o.cmd == "inventory":
            return inventory(o.root, o.file)
        if o.cmd == "check":
            return check(o.root, o.all, o.issue)
        return update(o.root, o.reviewed)
    except subprocess.CalledProcessError as e:
        print(f"COULD NOT UPDATE THE ISSUE: {e.stderr or e}")
    except (CannotCheck, OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
        print(f"COULD NOT CHECK: {type(e).__name__}: {e}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
