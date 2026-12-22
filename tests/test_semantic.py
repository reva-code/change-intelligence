"""Semantic search: sources, the vector cache, filters and the API, with a fake embedder (no model download)."""
from __future__ import annotations

import hashlib
import re

import httpx
import numpy as np
import pytest

from changeintel import semantic as S


class WordEmbedder:
    """Bag of words hashed into 256 dimensions: texts that share words are close. Counts what it embeds."""

    def __init__(self):
        self.embedded = 0

    def _vec(self, text: str) -> np.ndarray:
        v = np.zeros(256, dtype=np.float32)
        for w in re.findall(r"[a-z]+", text.lower()):
            v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 256] += 1
        return v

    def embed(self, texts):
        self.embedded += len(texts)
        return S._normalise(np.stack([self._vec(t) for t in texts]))

    def embed_query(self, text):
        return S._normalise(self._vec(text)[None, :])[0]


ENTITIES = [
    {"kind": "Component", "metadata": {"name": "product-inventory-service", "description": "Keeps products and their status",
                                       "annotations": {"backstage.io/techdocs-ref": "dir:."}},
     "spec": {"type": "service", "owner": "team-apex", "system": "subscription-engine"},
     "relations": [{"type": "ownedBy", "targetRef": "group:default/team-apex"}]},
    {"kind": "Group", "metadata": {"name": "team-apex", "namespace": "default"}, "spec": {"type": "team"}},
]
TECHDOCS = {"docs": [{"location": "runbook/#restart", "title": "Restarting the inventory service",
                      "text": "Restart the product inventory service with the deploy pipeline when it stops answering."},
                     {"location": "", "title": "x", "text": "short"}]}


def fake_backstage(seen: list | None = None, techdocs_dir=None) -> S.Backstage:
    def handler(req: httpx.Request):
        if seen is not None:
            seen.append((req.url.path, req.headers.get("authorization")))
        if req.url.path == "/api/catalog/entities/by-query":
            return httpx.Response(200, json={"items": ENTITIES, "pageInfo": {}})
        if req.url.path == "/api/catalog/entities/by-name/component/default/product-inventory-service":
            return httpx.Response(200, json=ENTITIES[0])
        return httpx.Response(404)
    return S.Backstage("http://backstage.test", "static-token", transport=httpx.MockTransport(handler),
                       techdocs_dir=techdocs_dir or "/nonexistent")


def write_techdocs(root):
    import json
    d = root / "default" / "component" / "product-inventory-service" / "search"
    d.mkdir(parents=True)
    (d / "search_index.json").write_text(json.dumps(TECHDOCS))
    return root


def ctx_for(tmp_path, indexed, backstage=None, embedder=None):
    from types import SimpleNamespace
    store, _, repo, _ = indexed
    ctx = SimpleNamespace(store=store, repo=repo, s=SimpleNamespace(data=tmp_path),
                          blob=lambda path, line=None: f"https://github.com/example/mini-engine/blob/main/{path}"
                                                       + (f"#L{line}" if line else ""))
    return ctx, S.SemanticService(ctx, embedder or WordEmbedder(), backstage or S.Backstage(token=""))


def add_run(store, rid, ticket, title, created):
    store.save_run({"id": rid, "ticket_id": ticket, "title": title, "state": "done", "created_at": created,
                    "plan": {"steps": [{"title": "limit the number of pauses per year"}]}})


def test_code_and_runs_are_searchable_with_links(tmp_path, indexed):
    ctx, svc = ctx_for(tmp_path, indexed)
    add_run(ctx.store, "r1", "14", "Pause limit", 1)
    st = svc.refresh()
    assert st["error"] is None and st["by_source"]["code"] > 10 and st["by_source"]["run"] == 1
    assert st["skipped"] == {"catalog": "no Backstage token (CI_BACKSTAGE_TOKEN)", "doc": "no Backstage token (CI_BACKSTAGE_TOKEN)"}
    hit = svc.index.search("ProductService patch", k=1, sources=["code"])[0]
    assert hit["ref"].startswith("code:") and "ProductService" in hit["title"]
    assert hit["url"].startswith("https://github.com/example/mini-engine/blob/main/inventory/")
    run = svc.index.search("limit pauses per year", k=1, sources=["run"])[0]
    assert run == {**run, "ref": "run:r1", "url": "/change-intel?run=r1", "ticket": "14"}


def test_vectors_are_cached_so_a_refresh_only_embeds_what_changed(tmp_path, indexed):
    emb = WordEmbedder()
    ctx, svc = ctx_for(tmp_path, indexed, embedder=emb)
    first = svc.refresh()["last_build"]
    assert first["embedded"] == first["docs"] > 0 and emb.embedded == first["docs"]
    add_run(ctx.store, "r1", "14", "Pause limit", 1)
    second = svc.refresh()["last_build"]
    assert second["embedded"] == 1 and second["cached"] == first["docs"]
    assert (tmp_path / "semantic_cache.npz").exists()


def test_one_hit_per_ticket_and_filters(tmp_path, indexed):
    ctx, svc = ctx_for(tmp_path, indexed)
    for i in range(3):
        add_run(ctx.store, f"r{i}", "14", "Pause limit", i)
    add_run(ctx.store, "r9", "15", "Pause limit for trials", 9)
    svc.refresh()
    runs = svc.index.search("pause limit", k=10, sources=["run"])
    assert sorted(h["ticket"] for h in runs) == ["14", "15"]
    assert all(h["kind"] == "method" for h in svc.index.search("patch", k=5, kinds=["method"]))
    assert svc.index.search("patch", k=5, min_score=1.01) == []
    assert svc.index.search("   ") == []


def test_catalog_comes_from_backstage_with_the_static_token_and_techdocs_from_the_published_files(tmp_path, indexed):
    seen = []
    ctx, svc = ctx_for(tmp_path, indexed, backstage=fake_backstage(seen, write_techdocs(tmp_path / "site")))
    st = svc.refresh()
    assert st["skipped"] == {} and st["by_source"]["catalog"] == 2 and st["by_source"]["doc"] == 1   # "short" is dropped
    assert all(auth == "Bearer static-token" for _, auth in seen)
    c = svc.index.get("catalog:component:default/product-inventory-service")
    assert c.url == "/catalog/default/component/product-inventory-service" and "team-apex" in c.text
    d = svc.index.search("restart the inventory service", k=1, sources=["doc"])[0]
    assert d["ref"] == "doc:default/component/product-inventory-service/runbook/#restart"
    assert d["url"] == "/docs/default/component/product-inventory-service/runbook/#restart"


def test_backstage_down_skips_those_sources_and_keeps_the_rest(tmp_path, indexed):
    down = S.Backstage("http://backstage.test", "t", transport=httpx.MockTransport(
        lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused"))))
    _, svc = ctx_for(tmp_path, indexed, backstage=down)
    st = svc.refresh()
    assert st["skipped"]["catalog"].startswith("Backstage not reachable") and st["by_source"]["code"] > 0


def test_a_failed_build_is_reported_not_raised(tmp_path, indexed):
    class Broken(WordEmbedder):
        def embed(self, texts):
            raise RuntimeError("model missing")
    _, svc = ctx_for(tmp_path, indexed, embedder=Broken())
    assert svc.refresh()["error"] == "RuntimeError: model missing"


def test_the_backstage_token_is_read_from_the_secrets_file(tmp_path, monkeypatch):
    f = tmp_path / "backstage-engine.env"
    f.write_text("# made by start-backstage.sh\nCI_BACKSTAGE_TOKEN=abc123\n")
    monkeypatch.delenv("CI_BACKSTAGE_TOKEN", raising=False)
    monkeypatch.setenv("CI_BACKSTAGE_ENV_FILE", str(f))
    assert S.backstage_token() == "abc123"


# ── the API ───────────────────────────────────────────────────────────
@pytest.fixture()
def client(tmp_path, monkeypatch, indexed):
    from fastapi.testclient import TestClient
    from changeintel.api import Context, Settings, create_app
    from changeintel.azure import FixtureBoards
    (tmp_path / "items.json").write_text("[]")
    monkeypatch.setenv("CI_DATA_DIR", str(tmp_path))
    ctx = Context(Settings(), boards=FixtureBoards(tmp_path / "items.json"))
    ctx.store = indexed[0]
    ctx.semantic = S.SemanticService(ctx, WordEmbedder(), S.Backstage(token=""))
    return TestClient(create_app(ctx)), ctx


def test_api_search_waits_for_the_first_build(client):
    c, ctx = client
    assert c.get("/semantic/search", params={"q": "patch"}).status_code == 503
    assert c.post("/semantic/refresh").json()["docs"] > 0
    hits = c.get("/semantic/search", params={"q": "ProductService patch", "k": 3, "sources": "code"}).json()
    assert len(hits) == 3 and all(h["source"] == "code" for h in hits)
    assert c.get("/semantic/status").json()["model"] == S.MODEL


def test_the_engine_does_not_build_the_index_in_tests(tmp_path, monkeypatch):
    import threading
    from changeintel.api import Context, Settings, create_app
    from changeintel.azure import FixtureBoards
    (tmp_path / "items.json").write_text("[]")
    monkeypatch.setenv("CI_DATA_DIR", str(tmp_path))
    ctx = Context(Settings(), boards=FixtureBoards(tmp_path / "items.json"))
    create_app(ctx)
    assert ctx.semantic.auto is False and ctx.semantic.index.docs == [] and not ctx.semantic.backstage.enabled
    assert "semantic-index" not in {t.name for t in threading.enumerate()}


def test_entity_refs_and_summaries():
    assert S.parse_entity_ref("catalog:component:default/x") == ("component", "default", "x")
    assert S.parse_entity_ref("API:team-a/payments") == ("api", "team-a", "payments")
    assert S.parse_entity_ref("product-inventory-service") == ("component", "default", "product-inventory-service")
    assert S.parse_entity_ref("../etc/passwd") is None and S.parse_entity_ref("a b") is None
    e = {**ENTITIES[0], "metadata": {**ENTITIES[0]["metadata"], "annotations": {
        "backstage.io/techdocs-ref": "dir:.", "backstage.io/managed-by-location": "url:https://x", "secret-ish": "x"}}}
    s = S.entity_summary(e)
    assert s["ref"] == "catalog:component:default/product-inventory-service" and s["annotations"] == {"backstage.io/techdocs-ref": "dir:."}
    assert s["relations"] == [{"type": "ownedBy", "target": "group:default/team-apex"}]


def test_catalog_entity_endpoint(client):
    c, ctx = client
    assert c.get("/catalog/entity", params={"ref": "component:default/x"}).status_code == 503     # no token
    ctx.semantic.backstage = fake_backstage()
    r = c.get("/catalog/entity", params={"ref": "catalog:component:default/product-inventory-service"})
    assert r.status_code == 200 and r.json()["spec"]["owner"] == "team-apex"
    assert c.get("/catalog/entity", params={"ref": "component:default/nope"}).status_code == 404
    assert c.get("/catalog/entity", params={"ref": "a/b/c"}).status_code == 400


def test_a_table_links_to_its_entity_class(tmp_path, indexed):
    _, svc = ctx_for(tmp_path, indexed)
    svc.refresh()
    t = next(d for d in svc.index.docs if d.kind == "table" and d.title == "product")
    assert t.url == "https://github.com/example/mini-engine/blob/main/inventory/src/main/java/x/inv/Product.java#L2"
