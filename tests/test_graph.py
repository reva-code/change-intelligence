def edges(g, kind):
    return {(e.src, e.dst) for e in g.edges.values() if e.kind == kind}


INV = "inventory/x.inv."


def test_graph_structure(indexed):
    store, *_ = indexed
    g = store.load_graph()
    assert g.nodes["module:inventory"].attrs["port"] == 8084
    assert g.nodes["module:inventory"].attrs["tmf_api"] == "TMF637"
    assert g.nodes["repo:mini-engine"].attrs["tests_skipped_by_default"] is True
    svc = f"class:{INV}ProductService"
    ctl = f"class:{INV}ProductController"
    assert (ctl, svc) in edges(g, "INJECTS")
    assert (f"method:{INV}ProductController#patch(String,Status)", f"method:{INV}ProductService#patch(String,Status)") in edges(g, "CALLS")
    assert (f"method:{INV}ProductService#patch(String,Status)", f"method:{INV}StatusMachine#validate(Status,Status)") in edges(g, "CALLS")
    assert (f"class:{INV}ProductRepository", f"class:{INV}Product") in edges(g, "PERSISTS")
    assert (f"class:{INV}Product", "table:inventory:product") in edges(g, "MAPS_TO")
    assert "endpoint:inventory:PATCH /api/v4/product/{}" in g.nodes
    assert (f"method:{INV}ProductService#patch(String,Status)", "event:ProductStateChangeEvent") in edges(g, "PUBLISHES")


def test_cross_service_http_edge_resolved_through_config_port(indexed):
    store, *_ = indexed
    g = store.load_graph()
    calls = [e for e in g.edges.values() if e.kind == "HTTP_CALLS"]
    assert [(e.src.split("#")[1], e.dst, e.derivation) for e in calls] == [
        ("isActive(String)", "endpoint:inventory:GET /api/v4/product/{}", "config-url")]
    assert ("module:usage", "module:inventory") in edges(g, "CALLS_SERVICE")


def test_tests_vs_mocks(indexed):
    store, *_ = indexed
    g = store.load_graph()
    t = f"method:{INV}ProductServiceTest#patch_rejectsSameStatus()"
    assert (t, f"method:{INV}ProductService#patch(String,Status)") in edges(g, "TESTS")
    # stubbing the mocked repository is not "testing" it
    assert not any(s == t and "ProductRepository" in d for s, d in edges(g, "TESTS"))
    assert (f"class:{INV}ProductControllerTest", f"class:{INV}ProductService") in edges(g, "MOCKS")
    assert (f"class:{INV}ProductControllerTest", f"class:{INV}ProductController") in edges(g, "TESTS")  # @WebMvcTest
    assert (f"method:{INV}ProductControllerTest#get_returns200()", "endpoint:inventory:GET /api/v4/product/{}") in edges(g, "TESTS")


def test_incremental_update_parses_only_changed_files(indexed):
    from .conftest import git
    store, ix, repo, snap = indexed
    assert snap["kind"] == "full"
    assert ix.index()["noop"] is True
    f = repo.path / "inventory/src/main/java/x/inv/ProductService.java"
    f.write_text(f.read_text().replace("public void untestedHelper", "public void pause(String id) { get(id); }\n    public void untestedHelper"))
    git(repo.path, "commit", "-qam", "add pause")
    r = ix.index()
    assert r["kind"] == "incremental"
    assert r["stats"]["parsed"] == 1 and r["stats"]["cached"] > 10
    assert r["stats"]["changed_files"] == ["inventory/src/main/java/x/inv/ProductService.java"]
    assert r["stats"]["delta"]["nodes_added"] >= 2  # the new method + the new commit node
    g = store.load_graph()
    assert f"method:{INV}ProductService#pause(String)" in g.nodes
    changes = store.snapshot_changes(r["id"])
    assert {"entity": "node", "key": f"method:{INV}ProductService#pause(String)", "op": "add"} in changes


def test_qualified_nested_types_link_to_the_nested_class_only(tmp_path):
    from changeintel.graph_builder import build_graph
    from changeintel.java_extract import extract_java
    facts = {
        "m/pom.xml": {"lang": "pom", "artifactId": "m", "dependencies": []},
        "m/src/main/java/a/Dto.java": extract_java(b"package a; public class Dto { public static class Ref {} }"),
        "m/src/main/java/a/Mapper.java": extract_java(b"package a; public class Mapper { public Dto.Ref toRef(Dto d) { return null; } }"),
    }
    g = build_graph("r", None, None, facts)
    out = {(e.kind, e.dst) for e in g.out["method:m/a.Mapper#toRef(Dto)"]}
    assert ("RETURNS", "class:m/a.Dto.Ref") in out
    assert ("RETURNS", "class:m/a.Dto") not in out
    assert ("ACCEPTS", "class:m/a.Dto") in out
