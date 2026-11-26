"""Per-file Java fact extraction with tree-sitter.

Produces a plain-dict "facts" record per file. Facts are cached by content hash,
so re-indexing only re-parses files whose content changed. Cross-file resolution
(types, calls, endpoints) happens later in the linker, which works on facts only.
"""
from __future__ import annotations

import re
from functools import lru_cache

import tree_sitter_java as tsj
from tree_sitter import Language, Node, Parser

FACTS_VERSION = 5  # bump when the facts shape changes; invalidates the cache

_LANG = Language(tsj.language())

MAPPING_ANNOTATIONS = {
    "GetMapping": "GET", "PostMapping": "POST", "PutMapping": "PUT",
    "PatchMapping": "PATCH", "DeleteMapping": "DELETE", "RequestMapping": None,
}
# MockMvc request builders used in tests: patch("/x"), get("/x") ...
MOCKMVC_BUILDERS = {"get": "GET", "post": "POST", "put": "PUT", "patch": "PATCH", "delete": "DELETE"}


@lru_cache(maxsize=1)
def _parser() -> Parser:
    return Parser(_LANG)


def _t(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _base_type(type_text: str) -> str:
    """'List<ProductDto>' -> 'List'; 'com.x.Foo[]' -> 'Foo'; 'Map.Entry' -> 'Entry'."""
    t = re.sub(r"<.*>", "", type_text).replace("[]", "").replace("...", "").strip()
    t = re.sub(r"@\w+(\([^)]*\))?\s*", "", t).strip()  # inline annotations
    return t.split(".")[-1] if t else t


def _type_names(type_text: str) -> list[str]:
    """All capitalised identifiers inside a type expression, e.g. Map<String, List<Foo>>."""
    return [n for n in re.findall(r"[A-Za-z_][\w]*", type_text) if n[:1].isupper()]


def _string_value(node: Node) -> str | None:
    if node.type == "string_literal":
        s = _t(node)
        return s[1:-1] if s.startswith('"') and s.endswith('"') else s
    return None


def _annotations(modifiers: Node | None) -> list[dict]:
    out = []
    if modifiers is None:
        return out
    for ch in modifiers.children:
        if ch.type not in ("marker_annotation", "annotation"):
            continue
        name = _t(ch.child_by_field_name("name")).split(".")[-1]
        args: dict[str, list[str]] = {}
        raw_args = ch.child_by_field_name("arguments")
        if raw_args is not None:
            for a in raw_args.named_children:
                if a.type == "element_value_pair":
                    key = _t(a.child_by_field_name("key"))
                    args[key] = _flatten_values(a.child_by_field_name("value"))
                else:
                    args.setdefault("value", []).extend(_flatten_values(a))
        out.append({"name": name, "args": args})
    return out


def _flatten_values(node: Node | None) -> list[str]:
    if node is None:
        return []
    if node.type == "string_literal":
        return [_string_value(node) or ""]
    if node.type == "element_value_array_initializer":
        vals = []
        for c in node.named_children:
            vals.extend(_flatten_values(c))
        return vals
    if node.type == "binary_expression":  # "a" + "b"
        parts = [_flatten_values(c) for c in node.named_children]
        if all(len(p) == 1 for p in parts):
            return ["".join(p[0] for p in parts)]
    return [_t(node)]


def _ann(anns: list[dict], name: str) -> dict | None:
    return next((a for a in anns if a["name"] == name), None)


class _MethodScope:
    def __init__(self, fields: dict[str, str], constants: dict[str, str] | None = None):
        self.fields = fields
        self.constants = dict(constants or {})
        self.locals: dict[str, str] = {}

    def type_of(self, ident: str) -> str | None:
        return self.locals.get(ident) or self.fields.get(ident)


def _eval_str(node: Node | None, scope: "_MethodScope") -> str | None:
    """Constant-fold a string expression. Unknown variable parts become '{*}'.
    Returns None when the expression contains no string literal or constant at all."""
    if node is None:
        return None
    if node.type == "string_literal":
        return _string_value(node)
    if node.type == "parenthesized_expression" and node.named_children:
        return _eval_str(node.named_children[0], scope)
    if node.type == "identifier":
        return scope.constants.get(_t(node))
    if node.type == "field_access":
        return scope.constants.get(_t(node.child_by_field_name("field")))
    if node.type == "binary_expression":
        op = node.child_by_field_name("operator")
        if op is None or _t(op) != "+":
            return None
        left = _eval_str(node.child_by_field_name("left"), scope)
        right = _eval_str(node.child_by_field_name("right"), scope)
        if left is None and right is None:
            return None
        return (left if left is not None else "{*}") + (right if right is not None else "{*}")
    return None


def _receiver_info(obj: Node | None, scope: _MethodScope) -> tuple[str, str | None]:
    """Return (receiver_kind, receiver_type_simple_name).

    receiver_kind: 'self' (no object / this), 'var' (typed variable), 'static'
    (Capitalised identifier, likely a class), 'chain' (result of another call),
    'unknown'.
    """
    if obj is None:
        return "self", None
    if obj.type == "this":
        return "self", None
    if obj.type == "identifier":
        name = _t(obj)
        typ = scope.type_of(name)
        if typ:
            return "var", _base_type(typ)
        if name[:1].isupper():
            return "static", name
        return "unknown", None
    if obj.type == "field_access":
        o = obj.child_by_field_name("object")
        f = _t(obj.child_by_field_name("field"))
        if o is not None and o.type == "this":
            typ = scope.fields.get(f)
            return ("var", _base_type(typ)) if typ else ("unknown", None)
        return "unknown", None
    if obj.type == "method_invocation":
        return "chain", None
    if obj.type == "object_creation_expression":
        return "var", _base_type(_t(obj.child_by_field_name("type")))
    return "unknown", None


def _walk(node: Node):
    stack = [node]
    while stack:
        n = stack.pop()
        yield n
        # do not descend into nested/anonymous class bodies' own declarations
        stack.extend(reversed(n.children))


def _collect_body(body: Node | None, scope: _MethodScope) -> dict:
    calls, strings, created, type_refs, mockmvc, const_refs = [], [], [], set(), [], set()
    if body is None:
        return {"calls": calls, "strings": strings, "creates": created, "type_refs": [], "http_requests": mockmvc,
                "const_refs": []}
    for n in _walk(body):
        if n.type == "local_variable_declaration":
            typ = _t(n.child_by_field_name("type"))
            for d in n.children_by_field_name("declarator"):
                scope.locals[_t(d.child_by_field_name("name"))] = typ
            type_refs.update(_type_names(typ))
        elif n.type in ("enhanced_for_statement",):
            typ = _t(n.child_by_field_name("type"))
            scope.locals[_t(n.child_by_field_name("name"))] = typ
            type_refs.update(_type_names(typ))
        elif n.type == "lambda_expression":
            pass
        elif n.type == "method_invocation":
            name = _t(n.child_by_field_name("name"))
            obj = n.child_by_field_name("object")
            rkind, rtype = _receiver_info(obj, scope)
            args = n.child_by_field_name("arguments")
            argc = len(args.named_children) if args is not None else 0
            calls.append({
                "name": name, "receiver_kind": rkind, "receiver_type": rtype,
                "receiver_text": _t(obj)[:80] if obj is not None else None,
                "argc": argc, "line": n.start_point[0] + 1,
            })
            if args is not None:
                for i, a in enumerate(args.named_children):
                    if a.type not in ("string_literal", "binary_expression", "identifier", "field_access"):
                        continue
                    v = _eval_str(a, scope)
                    if not v or not ("/" in v or "${" in v) or len(v) > 300:
                        continue
                    strings.append({"value": v, "call": name, "receiver_type": rtype, "arg": i,
                                    "receiver_text": _t(obj)[-60:] if obj is not None else None})
                    if i == 0 and name in MOCKMVC_BUILDERS and v.startswith(("/", "${")):
                        mockmvc.append({"method": MOCKMVC_BUILDERS[name], "path": v, "line": n.start_point[0] + 1})
        elif n.type == "object_creation_expression":
            typ = _t(n.child_by_field_name("type"))
            created.append(_base_type(typ))
            type_refs.update(_type_names(typ))
        elif n.type in ("cast_expression", "instanceof_expression", "class_literal"):
            type_refs.update(_type_names(_t(n.child_by_field_name("type") or n)))
        elif n.type == "identifier":
            # Capitalised bare identifiers are usually static refs to classes / enum types.
            s = _t(n)
            if s in scope.constants and s not in scope.locals:
                const_refs.add(s)
            elif s[:1].isupper() and not s.isupper():
                type_refs.add(s)
        elif n.type == "field_access":
            o = n.child_by_field_name("object")
            if o is not None and o.type == "identifier" and _t(o)[:1].isupper():
                type_refs.add(_t(o))
    return {"calls": calls, "strings": strings, "creates": created,
            "type_refs": sorted(type_refs), "http_requests": mockmvc, "const_refs": sorted(const_refs)}


def _params(node: Node | None) -> list[dict]:
    out = []
    if node is None:
        return out
    for p in node.named_children:
        if p.type in ("formal_parameter", "spread_parameter"):
            typ_node = p.child_by_field_name("type")
            name_node = p.child_by_field_name("name")
            if typ_node is None:  # spread_parameter layout differs
                typ_node = next((c for c in p.named_children if c.type.endswith("type")), None)
                name_node = next((c for c in p.named_children if c.type == "variable_declarator"), None)
                name_node = name_node.child_by_field_name("name") if name_node is not None else None
            mods = next((c for c in p.children if c.type == "modifiers"), None)
            out.append({"name": _t(name_node), "type": _t(typ_node), "annotations": _annotations(mods)})
    return out


def _class_facts(node: Node, package: str, outer: str | None) -> list[dict]:
    kind = {"class_declaration": "class", "interface_declaration": "interface",
            "enum_declaration": "enum", "record_declaration": "record",
            "annotation_type_declaration": "annotation"}[node.type]
    name = _t(node.child_by_field_name("name"))
    qual = f"{outer}.{name}" if outer else name
    mods = next((c for c in node.children if c.type == "modifiers"), None)
    anns = _annotations(mods)

    extends, implements = [], []
    sup = node.child_by_field_name("superclass")
    if sup is not None:
        extends = [_t(c) for c in sup.named_children]
    ints = node.child_by_field_name("interfaces")
    if ints is not None:
        for tl in ints.named_children:
            implements.extend(_t(c) for c in tl.named_children)
    if kind == "interface":
        ext = next((c for c in node.children if c.type == "extends_interfaces"), None)
        if ext is not None:
            for tl in ext.named_children:
                extends.extend(_t(c) for c in tl.named_children)

    body = node.child_by_field_name("body")
    fields: dict[str, str] = {}
    field_list, methods, nested, enum_constants = [], [], [], []
    if kind == "record":
        for p in _params(node.child_by_field_name("parameters")):
            fields[p["name"]] = p["type"]
            field_list.append({"name": p["name"], "type": p["type"], "annotations": p["annotations"], "line": node.start_point[0] + 1})

    members = body.named_children if body is not None else []
    if body is not None and body.type == "enum_body":
        for c in body.named_children:
            if c.type == "enum_constant":
                enum_constants.append(_t(c.child_by_field_name("name")))
            elif c.type == "enum_body_declarations":
                members = c.named_children
    # first pass: fields (so method bodies can resolve receivers)
    for m in members:
        if m.type in ("field_declaration", "constant_declaration"):
            typ = _t(m.child_by_field_name("type"))
            fmods = next((c for c in m.children if c.type == "modifiers"), None)
            fanns = _annotations(fmods)
            for d in m.children_by_field_name("declarator"):
                fname = _t(d.child_by_field_name("name"))
                fields[fname] = typ
                value = d.child_by_field_name("value")
                field_list.append({
                    "name": fname, "type": typ, "annotations": fanns,
                    "static": "static" in _t(fmods), "final": "final" in _t(fmods),
                    "value": _string_value(value) if value is not None else None,
                    "line": m.start_point[0] + 1,
                })
    constants: dict[str, str] = {}
    value_keys: list[str] = []
    for f in field_list:
        if f.get("value") is not None and f.get("final"):
            constants[f["name"]] = f["value"]
        va = _ann(f["annotations"], "Value")
        if va and va["args"].get("value"):
            key = va["args"]["value"][0]
            constants[f["name"]] = key
            value_keys.append(key)
    for m in members:  # @Value on constructor params: Foo(@Value("${x}") String url)
        if m.type == "constructor_declaration":
            for p in _params(m.child_by_field_name("parameters")):
                va = _ann(p["annotations"], "Value")
                if va and va["args"].get("value"):
                    value_keys.append(va["args"]["value"][0])
                    constants[p["name"]] = va["args"]["value"][0]
    for m in members:
        if m.type in ("method_declaration", "constructor_declaration", "compact_constructor_declaration"):
            mmods = next((c for c in m.children if c.type == "modifiers"), None)
            manns = _annotations(mmods)
            params = _params(m.child_by_field_name("parameters"))
            scope = _MethodScope(fields, constants)
            for p in params:
                scope.locals[p["name"]] = p["type"]
                if not _ann(p["annotations"], "Value"):
                    scope.constants.pop(p["name"], None)  # param shadows a constant
            body_facts = _collect_body(m.child_by_field_name("body"), scope)
            ret = _t(m.child_by_field_name("type")) if m.type == "method_declaration" else None
            mname = _t(m.child_by_field_name("name")) if m.type == "method_declaration" else "<init>"
            modtext = _t(mmods)
            methods.append({
                "name": mname,
                "params": params,
                "return_type": ret,
                "annotations": manns,
                "visibility": "public" if "public" in modtext else "private" if "private" in modtext
                else "protected" if "protected" in modtext else ("public" if kind == "interface" else "package"),
                "static": "static" in modtext,
                "line_start": m.start_point[0] + 1,
                "line_end": m.end_point[0] + 1,
                "loc": m.end_point[0] - m.start_point[0] + 1,
                "complexity": _complexity(m),
                **body_facts,
            })
        elif m.type in ("class_declaration", "interface_declaration", "enum_declaration",
                        "record_declaration", "annotation_type_declaration"):
            nested.extend(_class_facts(m, package, qual))

    rec = {
        "name": name, "qualname": qual, "fqn": f"{package}.{qual}" if package else qual,
        "kind": kind, "annotations": anns, "extends": extends, "implements": implements,
        "fields": field_list, "methods": methods, "enum_constants": enum_constants,
        "value_keys": value_keys,
        "line_start": node.start_point[0] + 1, "line_end": node.end_point[0] + 1,
        "outer": outer,
    }
    return [rec] + nested


_BRANCH_TYPES = {"if_statement", "for_statement", "enhanced_for_statement", "while_statement",
                 "do_statement", "catch_clause", "ternary_expression", "switch_label", "case"}


def _complexity(node: Node) -> int:
    """McCabe-style approximation: 1 + branches + boolean operators."""
    c = 1
    for n in _walk(node):
        if n.type in _BRANCH_TYPES:
            c += 1
        elif n.type == "binary_expression":
            op = n.child_by_field_name("operator")
            if op is not None and _t(op) in ("&&", "||"):
                c += 1
    return c


def extract_java(source: bytes) -> dict:
    tree = _parser().parse(source)
    root = tree.root_node
    package, imports, classes = "", [], []
    for ch in root.named_children:
        if ch.type == "package_declaration":
            package = _t(next((c for c in ch.named_children if c.type in ("scoped_identifier", "identifier")), None))
        elif ch.type == "import_declaration":
            txt = _t(ch).removeprefix("import").removesuffix(";").strip()
            static = txt.startswith("static ")
            txt = txt.removeprefix("static ").strip()
            imports.append({"name": txt, "static": static, "wildcard": txt.endswith(".*")})
        elif ch.type in ("class_declaration", "interface_declaration", "enum_declaration",
                         "record_declaration", "annotation_type_declaration"):
            classes.extend(_class_facts(ch, package, None))
    src_text = source.decode("utf-8", "replace")
    generated = ("@Generated" in src_text and "openapi" in src_text.lower()) or "@javax.annotation.Generated" in src_text \
        or "@jakarta.annotation.Generated" in src_text
    return {
        "lang": "java", "package": package, "imports": imports, "classes": classes,
        "loc": src_text.count("\n") + 1, "generated": generated,
        "parse_errors": root.has_error,
    }
