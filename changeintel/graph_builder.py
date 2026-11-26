"""Linker: turns per-file facts into the code intelligence graph.

Every edge records how it was derived (`derivation`) and how sure we are (`confidence`), so the
UI can always answer "why is this connected?". Derivations:

  ast              resolved from syntax + imports/fields/params/locals types
  spring           Spring semantics (DI, request mappings, slices, JPA repositories)
  config-url       HTTP call resolved through application config base URLs + server.port
  http-path        a test request path matched to an endpoint template
  maven            POM module dependency
  name-convention  FooTest -> Foo
  lombok-accessor  call to a generated getter/setter/builder on a project type
  inherited        call to a method not declared in the project (e.g. JpaRepository.save)
"""
from __future__ import annotations

import re
from collections import defaultdict
from pathlib import PurePosixPath

from .project_extract import resolve_placeholders
from .store import Edge, Graph, Node

STEREOTYPES = [
    ("RestController", "controller"), ("Controller", "controller"), ("ControllerAdvice", "exception-handler"),
    ("RestControllerAdvice", "exception-handler"), ("Service", "service"), ("Repository", "repository"),
    ("Entity", "entity"), ("Embeddable", "entity"), ("Configuration", "config"), ("Component", "component"),
    ("Mapper", "mapper"), ("SpringBootApplication", "application"), ("FeignClient", "client"),
]
SPRING_BEAN = {"service", "controller", "repository", "component", "config", "client", "mapper", "exception-handler",
               "application"}
REPO_BASES = {"JpaRepository", "CrudRepository", "PagingAndSortingRepository", "JpaSpecificationExecutor",
              "ListCrudRepository", "R2dbcRepository", "MongoRepository"}
RELATION_ANN = {"OneToMany", "ManyToOne", "OneToOne", "ManyToMany", "ElementCollection", "Embedded"}
TEST_ANN = {"Test", "ParameterizedTest", "RepeatedTest", "TestFactory"}
MOCK_ANN = {"Mock", "MockBean", "MockitoBean", "Spy", "SpyBean"}
HTTP_CALL_METHODS = {"getForObject": "GET", "getForEntity": "GET", "postForObject": "POST", "postForEntity": "POST",
                     "put": "PUT", "patchForObject": "PATCH", "delete": "DELETE", "exchange": None, "uri": None,
                     "baseUrl": None}
EXTERNAL_IMPORTS = [
    ("com.razorpay", "razorpay", "Razorpay payment gateway"),
    ("com.stripe", "stripe", "Stripe payment gateway"),
    ("org.springframework.mail", "smtp", "SMTP mail server"),
    ("jakarta.mail", "smtp", "SMTP mail server"),
    ("javax.mail", "smtp", "SMTP mail server"),
    ("com.twilio", "twilio", "Twilio SMS"),
    ("org.apache.kafka", "kafka", "Kafka broker"),
    ("org.springframework.kafka", "kafka", "Kafka broker"),
    ("org.springframework.amqp", "rabbitmq", "RabbitMQ broker"),
    ("software.amazon", "aws", "AWS"),
    ("com.google.firebase", "firebase", "Firebase"),
]
QUALIFIED_TYPE = r"(?<![\w.])[A-Z]\w*(?:\.[A-Z]\w*)*"
MAPPING_NAMES = {"GetMapping", "PostMapping", "PutMapping", "PatchMapping", "DeleteMapping", "RequestMapping"}
ACCESSOR = re.compile(r"^(get|set|is|has)[A-Z]|^(builder|build|toBuilder|equals|hashCode|toString)$")


def _norm_path(p: str) -> str:
    p = re.sub(r"\{[^}]*\}", "{}", p)
    p = re.sub(r"/+", "/", p)
    return p.rstrip("/") or "/"


def _path_matches(template: str, concrete: str) -> bool:
    """'/a/{}/b' matches '/a/123/b' and '/a/{*}/b'."""
    t, c = _norm_path(template).split("/"), _norm_path(concrete).split("/")
    if len(t) != len(c):
        return False
    return all(a == b or a == "{}" or b in ("{}", "{*}") or (b.startswith("{") and b.endswith("}")) for a, b in zip(t, c))


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


class Linker:
    def __init__(self, repo_name: str, repo_url: str | None, commit: str | None, facts: dict[str, dict]):
        self.repo_name, self.repo_url, self.commit = repo_name, repo_url, commit
        self.facts = facts
        self.g = Graph()
        self.repo_id = f"repo:{repo_name}"
        # indexes
        self.class_by_fqn: dict[tuple[str, str], str] = {}        # (module, fqn) -> class id
        self.classes_by_simple: dict[str, list[str]] = defaultdict(list)
        self.class_info: dict[str, dict] = {}                     # class id -> facts + context
        self.methods_by_class: dict[str, list[str]] = defaultdict(list)
        self.method_info: dict[str, dict] = {}
        self.module_deps: dict[str, set[str]] = defaultdict(set)
        self.module_config: dict[str, dict[str, dict[str, str]]] = defaultdict(dict)  # module -> profile -> props
        self.endpoints: dict[str, list[str]] = defaultdict(list)  # module -> endpoint ids

    # ── helpers ────────────────────────────────────────────────
    @staticmethod
    def module_of(path: str) -> str | None:
        parts = PurePosixPath(path).parts
        return parts[0] if len(parts) > 1 and not parts[0].startswith(".") else None

    def node(self, **kw) -> Node:
        return self.g.add_node(Node(**kw))

    def edge(self, src, dst, kind, derivation, confidence, **attrs):
        self.g.add_edge(Edge(src, dst, kind, derivation, round(confidence, 2), attrs))

    def visible_modules(self, module: str) -> list[str]:
        return [module] + sorted(self.module_deps.get(module, ()))

    def resolve_qualified(self, name: str, ctx: dict) -> tuple[str | None, str, float]:
        """'ProductDto.AgreementRefDto' -> the nested class, never the outer one."""
        head, *rest = name.split(".")
        cid, der, conf = self.resolve_type(head, ctx)
        if not cid or not rest:
            return cid, der, conf
        info = self.class_info[cid]
        nested = self.class_by_fqn.get((info["module"], info["facts"]["fqn"] + "." + ".".join(rest)))
        return (nested, der, conf) if nested else (None, "", 0)

    def resolve_type(self, simple: str, ctx: dict) -> tuple[str | None, str, float]:
        """Resolve a simple type name used in a file to a project class id."""
        if not simple or not simple[:1].isupper():
            return None, "", 0
        module, package, imports, outer_qual = ctx["module"], ctx["package"], ctx["imports"], ctx.get("qualname")
        vis = self.visible_modules(module)
        # nested class of the current class
        if outer_qual:
            for m in vis:
                cid = self.class_by_fqn.get((m, f"{package}.{outer_qual}.{simple}"))
                if cid:
                    return cid, "ast", 1.0
        for imp in imports:
            if imp["static"]:
                continue
            name = imp["name"]
            if not imp["wildcard"] and name.split(".")[-1] == simple:
                for m in vis:
                    cid = self.class_by_fqn.get((m, name))
                    if cid:
                        return cid, "ast", 1.0
                return None, "", 0  # imported from outside the project
        for m in vis:
            cid = self.class_by_fqn.get((m, f"{package}.{simple}" if package else simple))
            if cid:
                return cid, "ast", 1.0
        for imp in imports:
            if imp["wildcard"] and not imp["static"]:
                for m in vis:
                    cid = self.class_by_fqn.get((m, imp["name"][:-2] + "." + simple))
                    if cid:
                        return cid, "ast", 0.95
        cands = [c for c in self.classes_by_simple.get(simple, []) if self.class_info[c]["module"] in vis]
        if len(cands) == 1:
            return cands[0], "name-heuristic", 0.5
        return None, "", 0

    # ── build ──────────────────────────────────────────────────
    def build(self) -> Graph:
        self._repo_and_modules()
        self._files_and_declarations()
        self._config()
        self._class_edges()
        self._method_edges()
        self._http_edges()
        self._data_edges()
        self._event_edges()
        self._test_edges()
        self._ci()
        self._rollups()
        return self.g

    def _repo_and_modules(self):
        root_pom = self.facts.get("pom.xml", {})
        readme = self.facts.get("README.md", {})
        self.node(id=self.repo_id, kind="repository", name=self.repo_name, file=None,
                  attrs={"url": self.repo_url, "commit": self.commit, "description": root_pom.get("description"),
                         "parent": root_pom.get("parent"), "java_version": root_pom.get("properties", {}).get("java.version"),
                         "tests_skipped_by_default": root_pom.get("properties", {}).get("maven.test.skip") == "true"
                         or root_pom.get("properties", {}).get("skipTests") == "true",
                         "title": readme.get("title")})
        meta: dict[str, dict] = {}
        for t in readme.get("tables", []):
            for row in t["rows"]:
                svc = row.get("Service")
                if svc:
                    meta[svc] = {"tmf_api": row.get("TMF API"), "team": row.get("Team")}
        built = set(root_pom.get("modules", []))
        commented = set(root_pom.get("commented_modules", []))
        module_dirs = {self.module_of(p) for p in self.facts if self.module_of(p)}
        artifact_to_module = {}
        for mdir in sorted(module_dirs | built | commented):
            pom = self.facts.get(f"{mdir}/pom.xml", {})
            has_files = mdir in module_dirs
            status = "built" if mdir in built else "disabled" if mdir in commented else "orphan"
            if not has_files and status != "built":
                status = "missing"
            nid = f"module:{mdir}"
            self.node(id=nid, kind="module", name=mdir, module=mdir, file=f"{mdir}/pom.xml" if pom else None,
                      attrs={"status": status, "artifactId": pom.get("artifactId"), "description": pom.get("description"),
                             **meta.get(mdir, {})})
            self.edge(self.repo_id, nid, "CONTAINS", "maven", 1.0)
            if pom.get("artifactId"):
                artifact_to_module[pom["artifactId"]] = mdir
        for mdir in module_dirs:
            pom = self.facts.get(f"{mdir}/pom.xml", {})
            for dep in pom.get("dependencies", []):
                a = dep.get("artifactId")
                if a in artifact_to_module and artifact_to_module[a] != mdir:
                    self.module_deps[mdir].add(artifact_to_module[a])
                    self.edge(f"module:{mdir}", f"module:{artifact_to_module[a]}", "DEPENDS_ON", "maven", 1.0)
                elif a:
                    did = f"dep:{dep.get('groupId')}:{a}"
                    self.node(id=did, kind="dependency", name=a, attrs={"groupId": dep.get("groupId"), "version": dep.get("version")})
                    self.edge(f"module:{mdir}", did, "DEPENDS_ON", "maven", 1.0, scope=[dep.get("scope") or "compile"])

    def _files_and_declarations(self):
        for path, f in sorted(self.facts.items()):
            module = self.module_of(path)
            role = self._role(path, f)
            fid = f"file:{path}"
            self.node(id=fid, kind="file", name=PurePosixPath(path).name, module=module, file=path,
                      attrs={"lang": f.get("lang"), "role": role, "loc": f.get("loc"), "generated": f.get("generated", False)})
            if f.get("lang") == "java" and f.get("package"):
                pid = f"package:{module}/{f['package']}"
                self.node(id=pid, kind="package", name=f["package"], module=module,
                          attrs={"dir": str(PurePosixPath(path).parent)})
                self.edge(f"module:{module}" if module else self.repo_id, pid, "CONTAINS", "ast", 1.0)
                self.edge(pid, fid, "CONTAINS", "ast", 1.0)
            else:
                self.edge(f"module:{module}" if module else self.repo_id, fid, "CONTAINS", "ast", 1.0)
            if f.get("lang") != "java":
                continue
            is_test_file = role == "test"
            for c in f["classes"]:
                anns = {a["name"] for a in c["annotations"]}
                stereo = next((s for a, s in STEREOTYPES if a in anns), None)
                has_tests = any({a["name"] for a in m["annotations"]} & TEST_ANN for m in c["methods"])
                if stereo is None:
                    stereo = self._guess_stereotype(c, path, has_tests and is_test_file)
                kind = "test" if is_test_file and has_tests else "class"
                cid = f"class:{module}/{c['fqn']}"
                self.node(id=cid, kind=kind, name=c["qualname"], module=module, file=path,
                          line_start=c["line_start"], line_end=c["line_end"],
                          attrs={"fqn": c["fqn"], "type": c["kind"], "stereotype": stereo,
                                 "annotations": sorted(anns), "generated": f.get("generated", False),
                                 "test_type": self._test_type(anns) if kind == "test" else None,
                                 "enum_constants": c["enum_constants"] or None,
                                 "loc": c["line_end"] - c["line_start"] + 1})
                parent = f"class:{module}/{f['package']}.{c['outer']}" if c["outer"] else fid
                self.edge(parent, cid, "CONTAINS", "ast", 1.0)
                self.class_by_fqn[(module, c["fqn"])] = cid
                self.classes_by_simple[c["name"]].append(cid)
                self.class_info[cid] = {"facts": c, "module": module, "package": f["package"], "imports": f["imports"],
                                        "qualname": c["qualname"], "path": path, "stereotype": stereo,
                                        "is_test": kind == "test", "generated": f.get("generated", False)}
                for m in c["methods"]:
                    sig = ",".join(re.sub(r"<.*>", "", p["type"]).split(".")[-1] for p in m["params"])
                    mid = f"method:{module}/{c['fqn']}#{m['name']}({sig})"
                    manns = {a["name"] for a in m["annotations"]}
                    is_test_m = bool(manns & TEST_ANN) and kind == "test"
                    self.node(id=mid, kind="test_method" if is_test_m else "method",
                              name=f"{c['qualname']}.{m['name']}({sig})", module=module, file=path,
                              line_start=m["line_start"], line_end=m["line_end"],
                              attrs={"method": m["name"], "class": c["qualname"], "visibility": m["visibility"],
                                     "static": m["static"], "returns": m["return_type"], "params": sig,
                                     "annotations": sorted(manns), "complexity": m["complexity"], "loc": m["loc"],
                                     "generated": f.get("generated", False),
                                     "accessor": bool(ACCESSOR.match(m["name"])) and m["loc"] <= 4})
                    self.edge(cid, mid, "CONTAINS", "ast", 1.0)
                    self.methods_by_class[cid].append(mid)
                    self.method_info[mid] = {"facts": m, "class": cid}

    @staticmethod
    def _role(path: str, f: dict) -> str:
        if "/src/test/" in path:
            return "test"
        if "/src/generated/" in path or f.get("generated"):
            return "generated"
        lang = f.get("lang")
        if lang == "config":
            return "config"
        if lang == "sql":
            return "migration"
        if lang == "ci":
            return "ci"
        if lang == "markdown":
            return "docs"
        if lang == "pom":
            return "build"
        if path.endswith(("Dockerfile", "docker-compose.yml")):
            return "deploy"
        return "source" if lang == "java" else "other"

    @staticmethod
    def _guess_stereotype(c: dict, path: str, is_test: bool) -> str | None:
        if is_test:
            return "test"
        n, p = c["name"], path.lower()
        if c["kind"] == "enum":
            return "enum"
        if n.endswith(("Exception", "Error")):
            return "exception"
        if n.endswith(("Dto", "DTO", "Request", "Response")) or "/dto/" in p:
            return "dto"
        if n.endswith("Event") or "/event" in p:
            return "event"
        if n.endswith(("Client", "Adapter", "Gateway")) or "/client/" in p:
            return "client"
        if n.endswith("Mapper"):
            return "mapper"
        if c["kind"] == "interface" and ("/port/" in p or n.endswith(("Port", "UseCase"))):
            return "port"
        if "/model/" in p or "/entity/" in p:
            return "model"
        return None

    @staticmethod
    def _test_type(anns: set[str]) -> str:
        if "Testcontainers" in anns or "SpringBootTest" in anns:
            return "integration"
        if "WebMvcTest" in anns or "WebFluxTest" in anns:
            return "web-slice"
        if "DataJpaTest" in anns:
            return "data-slice"
        return "unit"

    def _ctx(self, cid: str) -> dict:
        i = self.class_info[cid]
        return {"module": i["module"], "package": i["package"], "imports": i["imports"], "qualname": i["qualname"]}

    def _config(self):
        for path, f in self.facts.items():
            if f.get("lang") != "config":
                continue
            module = self.module_of(path)
            if not module:
                continue
            profile = f.get("profile") or ("test" if "/src/test/" in path else "default")
            self.module_config[module].setdefault(profile, {}).update(f.get("props", {}))
        for module, profiles in self.module_config.items():
            props = profiles.get("default", {})
            mid = f"module:{module}"
            if mid not in self.g.nodes:
                continue
            port = resolve_placeholders(props.get("server.port", "")) or None
            ds = " ".join(resolve_placeholders(p.get("spring.datasource.url", "")) for p in profiles.values())
            dbs = sorted({d for d in ("h2", "mariadb", "mysql", "postgresql") if f"jdbc:{d}" in ds})
            self.g.nodes[mid].attrs.update({
                "port": int(port) if port and port.isdigit() else None,
                "app_name": props.get("spring.application.name"),
                "databases": dbs,
                "ddl_auto": next((resolve_placeholders(p["spring.jpa.hibernate.ddl-auto"]) for p in profiles.values()
                                  if "spring.jpa.hibernate.ddl-auto" in p), None),
                "profiles": sorted(profiles),
            })
            for profile, pr in profiles.items():
                for k, v in pr.items():
                    val = resolve_placeholders(v)
                    if not val.startswith(("http://", "https://")):
                        continue
                    cid = f"config:{module}:{k}"
                    self.node(id=cid, kind="config", name=k, module=module,
                              attrs={"value": val, "profile": profile})
                    self.edge(mid, cid, "CONTAINS", "spring", 1.0)

    def _class_edges(self):
        for cid, info in self.class_info.items():
            c, ctx = info["facts"], self._ctx(cid)
            fid = f"file:{info['path']}"
            for imp in info["imports"]:
                if imp["static"] or imp["wildcard"]:
                    continue
                for m in self.visible_modules(info["module"]):
                    target = self.class_by_fqn.get((m, imp["name"]))
                    if target:
                        self.edge(fid, f"file:{self.class_info[target]['path']}", "IMPORTS", "ast", 1.0)
                        break
            for kind, names in (("EXTENDS", c["extends"]), ("IMPLEMENTS", c["implements"])):
                for t in names:
                    base = re.sub(r"<.*>", "", t).split(".")[-1]
                    tid, der, conf = self.resolve_type(base, ctx)
                    if tid:
                        self.edge(cid, tid, kind, der, conf)
            # Spring DI: fields of bean classes (constructor injection via Lombok or explicit ctor)
            is_bean = info["stereotype"] in SPRING_BEAN
            ctor_params = [p for m in c["methods"] if m["name"] == "<init>" for p in m["params"]]
            for fdef in c["fields"]:
                fanns = {a["name"] for a in fdef["annotations"]}
                base = re.sub(r"<.*>", "", fdef["type"]).split(".")[-1]
                tid, der, conf = self.resolve_type(base, ctx)
                if not tid:
                    continue
                if info["is_test"] and fanns & MOCK_ANN:
                    self.edge(cid, tid, "MOCKS", "ast", 1.0, field=[fdef["name"]])
                elif info["is_test"] and fanns & {"Autowired", "InjectMocks", "Inject"}:
                    self.edge(cid, tid, "USES_TYPE", "spring", 0.9, field=[fdef["name"]])
                elif (is_bean and (fdef.get("final") and not fdef.get("static") or fanns & {"Autowired", "Inject"})) \
                        and self.class_info[tid]["stereotype"] in SPRING_BEAN | {"port", "client"} | {None}:
                    self.edge(cid, tid, "INJECTS", "spring", min(conf, 0.95), field=[fdef["name"]])
                else:
                    self.edge(cid, tid, "USES_TYPE", der, conf * 0.9)
            for p in ctor_params:
                base = re.sub(r"<.*>", "", p["type"]).split(".")[-1]
                tid, der, conf = self.resolve_type(base, ctx)
                if tid and is_bean:
                    self.edge(cid, tid, "INJECTS", "spring", min(conf, 0.95), field=[p["name"]])
            # type references in signatures and bodies
            refs = set()
            for m in c["methods"]:
                refs.update(m["type_refs"])
                refs.update(re.sub(r"<.*>", "", (m["return_type"] or "")).split(".")[-1:])
                for p in m["params"]:
                    refs.update(re.findall(QUALIFIED_TYPE, p["type"]))
            for r in refs:
                tid, der, conf = self.resolve_qualified(r, ctx)
                if tid and tid != cid:
                    self.edge(cid, tid, "USES_TYPE", der, conf * 0.8)
            # external integrations by import
            for imp in info["imports"]:
                for prefix, key, label in EXTERNAL_IMPORTS:
                    if imp["name"].startswith(prefix):
                        xid = f"external:{key}"
                        self.node(id=xid, kind="external", name=label, attrs={"detected_by": prefix})
                        self.edge(cid, xid, "INTEGRATES_WITH", "ast", 0.9, imports=[imp["name"]])

    def _methods_named(self, cid: str, name: str, argc: int | None) -> list[str]:
        """Methods called `name` on class cid or its project superclasses/interfaces."""
        seen, todo, out = set(), [cid], []
        while todo:
            c = todo.pop()
            if c in seen:
                continue
            seen.add(c)
            ms = [m for m in self.methods_by_class.get(c, []) if self.method_info[m]["facts"]["name"] == name]
            if argc is not None:
                exact = [m for m in ms if len(self.method_info[m]["facts"]["params"]) == argc
                         or any("..." in p["type"] for p in self.method_info[m]["facts"]["params"])]
                ms = exact or ms
            out.extend(ms)
            if out:
                break
            todo.extend(e.dst for e in self.g.out.get(c, []) if e.kind in ("EXTENDS", "IMPLEMENTS"))
        return out

    def _implementations(self, cid: str) -> list[str]:
        return [e.src for e in self.g.inc.get(cid, []) if e.kind in ("IMPLEMENTS", "EXTENDS")]

    def _method_edges(self):
        for mid, minfo in self.method_info.items():
            cid = minfo["class"]
            info = self.class_info[cid]
            ctx = self._ctx(cid)
            mocks = {e.dst for e in self.g.out.get(cid, []) if e.kind == "MOCKS"}
            if not info["is_test"]:
                f = minfo["facts"]
                for kind, types in (("RETURNS", [f["return_type"] or ""]), ("ACCEPTS", [p["type"] for p in f["params"]])):
                    for t in types:
                        for tn in re.findall(QUALIFIED_TYPE, t):
                            tid, der, conf = self.resolve_qualified(tn, ctx)
                            if tid and tid != cid:
                                self.edge(mid, tid, kind, der, conf)
            for call in minfo["facts"]["calls"]:
                name, rk, rt, argc = call["name"], call["receiver_kind"], call["receiver_type"], call["argc"]
                target_cls, der, conf = None, "ast", 1.0
                if rk == "self":
                    target_cls = cid
                elif rk in ("var", "static") and rt:
                    target_cls, der, conf = self.resolve_type(rt, ctx)
                if not target_cls:
                    continue
                if target_cls in mocks:
                    continue  # stubbing/verifying a mock is not exercising it
                targets = self._methods_named(target_cls, name, argc)
                kind = "CALLS"
                if info["is_test"] and not self.class_info[target_cls]["is_test"]:
                    kind = "TESTS"
                if targets:
                    for t in targets:
                        self.edge(mid, t, kind, der, conf * (0.95 if len(targets) > 1 else 1.0), lines=[call["line"]])
                    # interface call: also reach implementations (Spring wires one at runtime)
                    if self.class_info[target_cls]["facts"]["kind"] == "interface":
                        for impl in self._implementations(target_cls):
                            for t in self._methods_named(impl, name, argc):
                                self.edge(mid, t, kind, "spring", conf * 0.85, lines=[call["line"]], via=[target_cls])
                elif target_cls != cid:
                    derivation = "lombok-accessor" if ACCESSOR.match(name) else "inherited"
                    self.edge(mid, target_cls, kind, derivation, conf * 0.8, methods=[name], lines=[call["line"]])

    def _http_edges(self):
        # endpoints
        for cid, info in self.class_info.items():
            if info["stereotype"] != "controller":
                continue
            c = info["facts"]
            base = ""
            rm = next((a for a in c["annotations"] if a["name"] == "RequestMapping"), None)
            if rm:
                vals = rm["args"].get("value") or rm["args"].get("path") or [""]
                base = vals[0]
            module = info["module"]
            port = self.g.nodes[f"module:{module}"].attrs.get("port") if f"module:{module}" in self.g.nodes else None
            iface_maps: dict[str, list[dict]] = {}
            for e in self.g.out.get(cid, []):
                if e.kind == "IMPLEMENTS":
                    for im in self.methods_by_class.get(e.dst, []):
                        f = self.method_info[im]["facts"]
                        anns = [a for a in f["annotations"] if a["name"] in MAPPING_NAMES]
                        if anns:
                            iface_maps[f["name"]] = anns
            for mid in self.methods_by_class[cid]:
                m = self.method_info[mid]["facts"]
                own = [a for a in m["annotations"] if a["name"] in MAPPING_NAMES]
                for a in own or iface_maps.get(m["name"], []):
                    verb = {"GetMapping": "GET", "PostMapping": "POST", "PutMapping": "PUT", "PatchMapping": "PATCH",
                            "DeleteMapping": "DELETE"}.get(a["name"])
                    if verb is None:
                        ms = a["args"].get("method", [])
                        verb = ms[0].split(".")[-1] if ms else "ANY"
                    paths = a["args"].get("value") or a["args"].get("path") or [""]
                    for p in paths:
                        full = _norm_path(base + p) if (base + p) else "/"
                        eid = f"endpoint:{module}:{verb} {full}"
                        self.node(id=eid, kind="endpoint", name=f"{verb} {full}", module=module,
                                  file=info["path"], line_start=m["line_start"],
                                  attrs={"verb": verb, "path": full, "raw_path": base + p, "port": port,
                                         "handler": self.g.nodes[mid].name})
                        self.edge(mid, eid, "EXPOSES", "spring", 1.0)
                        self.edge(f"module:{module}", eid, "CONTAINS", "spring", 1.0)
                        self.endpoints[module].append(eid)
        # outbound calls
        port_to_module = {}
        for nid, n in self.g.nodes.items():
            if n.kind == "module" and n.attrs.get("port"):
                port_to_module.setdefault(n.attrs["port"], []).append(n.name)
        for mid, minfo in self.method_info.items():
            cid = minfo["class"]
            info = self.class_info[cid]
            if info["is_test"]:
                continue
            module = info["module"]
            class_keys = info["facts"].get("value_keys", [])
            for s in minfo["facts"]["strings"]:
                val, call = s["value"], s["call"]
                keys = re.findall(r"\$\{([^:}]+)", val)
                rest = re.sub(r"\$\{[^}]*\}", "", val)
                if not keys and val.startswith("/") and call in ("uri", "getForObject", "postForObject", "exchange",
                                                                  "postForEntity", "getForEntity", "put", "delete"):
                    keys = [re.sub(r"^\$\{|\}$|:.*$", "", k) for k in class_keys]
                if not keys:
                    continue
                for key in keys:
                    url = self._config_value(module, key)
                    if not url:
                        continue
                    m = re.match(r"https?://([^/:]+)(?::(\d+))?(/.*)?$", url)
                    if not m:
                        continue
                    port, base_path = int(m.group(2)) if m.group(2) else None, (m.group(3) or "")
                    full = _norm_path(base_path + rest) if (base_path + rest) else "/"
                    cfg_id = f"config:{module}:{key}"
                    if cfg_id in self.g.nodes:
                        self.edge(cid, cfg_id, "READS_CONFIG", "spring", 1.0)
                    targets = [t for t in port_to_module.get(port, []) if t != module]
                    if not targets:
                        xid = f"external:http:{m.group(1)}:{port}"
                        self.node(id=xid, kind="external", name=f"{m.group(1)}:{port}", attrs={"url": url})
                        self.edge(mid, xid, "HTTP_CALLS", "config-url", 0.6, path=[full], config_key=[key])
                        continue
                    for tmod in targets:
                        if cfg_id in self.g.nodes:
                            self.edge(cfg_id, f"module:{tmod}", "POINTS_TO", "config-url", 0.9)
                        if base_path and not rest:
                            continue  # base-url definition itself, the relative uri() call is linked separately
                        verb = HTTP_CALL_METHODS.get(call)
                        if verb is None and s.get("receiver_text"):
                            vm = re.search(r"\.(get|post|put|patch|delete)\(\)\s*$", s["receiver_text"])
                            verb = vm.group(1).upper() if vm else None
                        hits = [e for e in self.endpoints.get(tmod, [])
                                if _path_matches(self.g.nodes[e].attrs["path"], full)
                                and (verb is None or self.g.nodes[e].attrs["verb"] in (verb, "ANY"))]
                        if hits:
                            for e in hits:
                                self.edge(mid, e, "HTTP_CALLS", "config-url", 0.9 if len(hits) == 1 else 0.7,
                                          path=[full], config_key=[key])
                        else:
                            self.edge(mid, f"module:{tmod}", "HTTP_CALLS", "config-url", 0.6, path=[full],
                                      config_key=[key], unmatched=[True])

    def _config_value(self, module: str, key: str) -> str | None:
        for profile in ("default", "h2", "dev", "local"):
            v = self.module_config.get(module, {}).get(profile, {}).get(key)
            if v:
                return resolve_placeholders(v)
        for pr in self.module_config.get(module, {}).values():
            if key in pr:
                return resolve_placeholders(pr[key])
        return None

    def _data_edges(self):
        tables_by_module: dict[str, dict[str, str]] = defaultdict(dict)
        for cid, info in self.class_info.items():
            c = info["facts"]
            anns = {a["name"]: a for a in c["annotations"]}
            if "Entity" in anns:
                tname = None
                t = anns.get("Table")
                if t:
                    tname = (t["args"].get("name") or t["args"].get("value") or [None])[0]
                tname = (tname or _snake(c["name"])).lower()
                tid = f"table:{info['module']}:{tname}"
                self.node(id=tid, kind="table", name=tname, module=info["module"], attrs={"entity": c["fqn"]})
                self.edge(cid, tid, "MAPS_TO", "spring", 1.0)
                tables_by_module[info["module"]][tname] = tid
                for fdef in c["fields"]:
                    fanns = {a["name"] for a in fdef["annotations"]}
                    if fanns & RELATION_ANN:
                        for tn in re.findall(r"[A-Z]\w*", fdef["type"]):
                            tid2, der, conf = self.resolve_type(tn, self._ctx(cid))
                            if tid2 and tid2 != cid:
                                self.edge(cid, tid2, "RELATES_TO", "spring", 1.0, field=[fdef["name"]],
                                          relation=sorted(fanns & RELATION_ANN))
            if c["kind"] == "interface":
                for ext in c["extends"]:
                    base = re.sub(r"<.*>", "", ext).split(".")[-1]
                    if base in REPO_BASES:
                        generic = re.search(r"<\s*([\w.]+)", ext)
                        if generic:
                            eid, der, conf = self.resolve_type(generic.group(1).split(".")[-1], self._ctx(cid))
                            if eid:
                                self.edge(cid, eid, "PERSISTS", "spring", 1.0)
        for path, f in self.facts.items():
            if f.get("lang") != "sql":
                continue
            module = self.module_of(path)
            fid = f"file:{path}"
            for kind, tables in (("DEFINES", f["creates"]), ("ALTERS", f["alters"])):
                for t in tables:
                    tid = tables_by_module[module].get(t)
                    if not tid:
                        tid = f"table:{module}:{t}"
                        self.node(id=tid, kind="table", name=t, module=module, attrs={"entity": None})
                        tables_by_module[module][t] = tid
                    self.edge(fid, tid, kind, "ast", 1.0)

    def _event_edges(self):
        for cid, info in self.class_info.items():
            if info["is_test"]:
                continue
            consts = {f["name"]: f["value"] for f in info["facts"]["fields"]
                      if f.get("value") and re.fullmatch(r"[A-Z]\w+Event", f["value"] or "")}
            if not consts:
                continue
            for mid in self.methods_by_class[cid]:
                for ref in self.method_info[mid]["facts"].get("const_refs", []):
                    if ref in consts:
                        evid = f"event:{consts[ref]}"
                        self.node(id=evid, kind="event", name=consts[ref], module=info["module"],
                                  attrs={"publisher": info["facts"]["fqn"]})
                        self.edge(mid, evid, "PUBLISHES", "ast", 0.95, constant=[ref])
        events = {n.name.lower(): nid for nid, n in self.g.nodes.items() if n.kind == "event"}
        for module, eps in self.endpoints.items():
            for eid in eps:
                last = self.g.nodes[eid].attrs["path"].rsplit("/", 1)[-1].lower()
                if last in events:
                    self.edge(eid, events[last], "LISTENS_TO", "name-convention", 0.7)
        # the TMF hub: subscribers register callbacks at runtime and receive every published event
        hub = [e for eps in self.endpoints.values() for e in eps if self.g.nodes[e].attrs["path"].endswith("/hub")]
        if hub and events:
            xid = "external:webhook-subscribers"
            self.node(id=xid, kind="external", name="Event hub subscribers (registered at runtime)",
                      attrs={"note": "callback URLs are stored in EventSubscription rows, not in code"})
            for evid in events.values():
                self.edge(evid, xid, "DELIVERED_TO", "spring", 0.6)

    def _test_edges(self):
        for cid, info in self.class_info.items():
            if not info["is_test"]:
                continue
            c = info["facts"]
            # slice annotations name their subject: @WebMvcTest(ProductController.class)
            for a in c["annotations"]:
                if a["name"] in ("WebMvcTest", "WebFluxTest"):
                    for v in a["args"].get("value", []) + a["args"].get("controllers", []):
                        tid, der, conf = self.resolve_type(v.replace(".class", "").strip(), self._ctx(cid))
                        if tid:
                            self.edge(cid, tid, "TESTS", "spring", 0.95)
            # naming convention
            base = re.sub(r"(Test|Tests|IT|IntegrationTest|TestCase)$", "", c["name"])
            if base != c["name"]:
                tid, der, conf = self.resolve_type(base, self._ctx(cid))
                if tid and not self.class_info[tid]["is_test"]:
                    self.edge(cid, tid, "TESTS", "name-convention", 0.7)
            # request paths -> endpoints
            for mid in self.methods_by_class[cid]:
                for req in self.method_info[mid]["facts"]["http_requests"]:
                    for eps in (self.endpoints.get(info["module"], []),):
                        for eid in eps:
                            ep = self.g.nodes[eid].attrs
                            if ep["verb"] in (req["method"], "ANY") and _path_matches(ep["path"], req["path"]):
                                self.edge(mid, eid, "TESTS", "http-path", 0.9, lines=[req.get("line")])
            # aggregate method-level TESTS up to class level
            for mid in self.methods_by_class[cid]:
                for e in list(self.g.out.get(mid, [])):
                    if e.kind == "TESTS" and self.g.nodes[e.dst].kind == "method":
                        owner = self.method_info[e.dst]["class"]
                        self.edge(cid, owner, "TESTS", e.derivation, e.confidence * 0.95)

    def _ci(self):
        for path, f in self.facts.items():
            if f.get("lang") != "ci":
                continue
            ciid = f"ci:{path}"
            self.node(id=ciid, kind="ci", name=f.get("name") or path, file=path,
                      attrs={"runs_tests": f.get("runs_tests"), "java_versions": f.get("java_versions", []),
                   "steps": [s["name"] for s in f.get("steps", [])],
                             "commands": [s["run"] for s in f.get("steps", []) if s.get("run")]})
            self.edge(self.repo_id, ciid, "CONTAINS", "ast", 1.0)
            self.edge(ciid, f"file:{path}", "DEFINED_IN", "ast", 1.0)

    def _rollups(self):
        """Module-level summaries used by the overview and risk scoring."""
        for nid, n in list(self.g.nodes.items()):
            if n.kind != "module":
                continue
            m = n.name
            cls = [c for c, i in self.class_info.items() if i["module"] == m]
            n.attrs.update({
                "classes": sum(1 for c in cls if not self.class_info[c]["is_test"]),
                "test_classes": sum(1 for c in cls if self.class_info[c]["is_test"]),
                "endpoints": len(self.endpoints.get(m, [])),
                "is_service": any(self.class_info[c]["stereotype"] == "application" for c in cls),
            })
        # service-to-service rollup from method-level HTTP calls
        for e in list(self.g.edges.values()):
            if e.kind == "HTTP_CALLS":
                src_mod = self.g.nodes[e.src].module
                dst_mod = self.g.nodes[e.dst].module or self.g.nodes[e.dst].name
                if src_mod and f"module:{dst_mod}" in self.g.nodes and dst_mod != src_mod:
                    self.edge(f"module:{src_mod}", f"module:{dst_mod}", "CALLS_SERVICE", "config-url", e.confidence,
                              paths=e.attrs.get("path", []))


def build_graph(repo_name: str, repo_url: str | None, commit: str | None, facts: dict[str, dict]) -> Graph:
    return Linker(repo_name, repo_url, commit, facts).build()
