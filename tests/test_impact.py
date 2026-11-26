from changeintel.impact import Seed, analyze, coverage
from changeintel.risk import score

INV = "inventory/x.inv."


def test_status_machine_change_reaches_api_and_tests(indexed):
    store, *_ = indexed
    g = store.load_graph()
    r = analyze(g, [Seed(f"method:{INV}StatusMachine#validate(Status,Status)", "behavior")])
    names = {c["name"]: c for c in r["components"]}
    assert names["ProductService"]["level"] == "HIGH"
    assert "PATCH /api/v4/product/{}" in names
    ep = names["PATCH /api/v4/product/{}"]
    assert "ProductService.patch() calls StatusMachine.validate()" in ep["explanation"]
    assert any("patch_rejectsSameStatus" in t["name"] for t in r["tests"]["rerun"])


def test_entity_shape_change_crosses_service_boundary(indexed):
    store, *_ = indexed
    g = store.load_graph()
    r = analyze(g, [Seed(f"class:{INV}Product", "schema")])
    mods = {s["module"]: s for s in r["services"]}
    assert mods["usage"]["cross_service"] is True
    usage = next(i for i in r["impacted"] if i["name"].startswith("InventoryClient.isActive"))
    assert [e["kind"] for e in usage["path"]][-2:] == ["EXPOSES", "HTTP_CALLS"]
    assert "table:inventory:product" in {t["id"] for t in r["tables"]}


def test_missing_tests_and_coverage_kinds(indexed):
    store, *_ = indexed
    g = store.load_graph()
    assert coverage(g, f"method:{INV}ProductService#patch(String,Status)")["status"] == "direct"
    assert coverage(g, f"method:{INV}ProductController#get(String)")["status"] == "via-endpoint"
    r = analyze(g, [Seed(f"class:{INV}ProductService", "modify")])
    missing = {m["name"] for m in r["tests"]["missing"]}
    assert "ProductService.untestedHelper(String)" in missing
    assert "ProductService.patch(String,Status)" not in missing


def test_risk_is_explained(indexed):
    store, *_ = indexed
    g = store.load_graph()
    r = analyze(g, [Seed(f"class:{INV}Product", "schema")])
    s = score(g, r, plan=None, baselines=[{"module": "inventory", "summary": {"total": 4, "failed": 1, "errors": 0}}])
    assert 0 < s["score"] <= 100
    names = {f["name"]: f for f in s["factors"]}
    assert names["Downstream services"]["points"] > 0
    assert "already failing" in names["Safety net"]["detail"]
    assert sum(f["points"] for f in s["factors"]) >= s["score"]


def test_risk_scale_orders_changes_and_does_not_saturate(indexed):
    store, *_ = indexed
    g = store.load_graph()
    small = score(g, analyze(g, [Seed(f"method:{INV}StatusMachine#validate(Status,Status)", "behavior")]))
    big = score(g, analyze(g, [Seed(f"class:{INV}Product", "schema"), Seed(f"class:{INV}ProductService", "signature"),
                               Seed(f"method:{INV}StatusMachine#validate(Status,Status)", "behavior")]))
    assert small["score"] < big["score"] < 100
    assert all(f["points"] < f["max"] for f in big["factors"] if f["name"] != "Safety net")


def test_ci_already_failing_is_part_of_the_safety_net(indexed):
    store, *_ = indexed
    g = store.load_graph()
    r = analyze(g, [Seed(f"method:{INV}StatusMachine#validate(Status,Status)", "behavior")])
    red = {"state": "failure", "source": "commit", "errors": ["release version 21 not supported"]}
    a, b = score(g, r), score(g, r, ci_status=red)
    sn = lambda s: next(f for f in s["factors"] if f["name"] == "Safety net")
    assert sn(b)["points"] > sn(a)["points"]
    assert "CI is already failing on the base commit: release version 21 not supported" in sn(b)["detail"]
