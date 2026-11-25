from changeintel.facts import existing_callers, migrations, module_facts
from .conftest import FILES, git, write_repo


def test_module_facts_are_read_from_the_graph(indexed):
    store, ix, repo, _ = indexed
    f = module_facts(store.load_graph(), repo.path, "inventory")
    assert f["application_class"]["name"] == "InventoryApp"
    assert f["scheduling_enabled"] is False
    assert f["migrations"]["tool"] is None  # mini repo has no Flyway files


def test_flyway_next_version_and_existing_callers(indexed):
    store, ix, repo, _ = indexed
    write_repo(repo.path, {
        "inventory/src/main/resources/db/migration/V1__init.sql": "create table product (id varchar(36));",
        "inventory/src/main/resources/db/migration/V2__more.sql": "alter table product add column x int;",
        "inventory/src/main/java/x/inv/Scheduling.java": "package x.inv;\n@Configuration\n@EnableScheduling\npublic class Scheduling {}\n",
    })
    git(repo.path, "add", "-A"); git(repo.path, "commit", "-qm", "flyway")
    ix.index()
    g = store.load_graph()
    m = migrations(g, "inventory")
    assert m["tool"] == "Flyway" and m["next_file"].endswith("db/migration/V3__<description>.sql")
    assert module_facts(g, repo.path, "inventory")["scheduling_enabled"] is True
    callers = existing_callers(g, "inventory")
    assert [(c["caller"].split("(")[0], c["config_key"]) for c in callers] == [("InventoryClient.isActive", ["clients.inventory.base-url"])]
