import pytest

from tm1_migration.core.config import Connection
from tm1_migration.core.session import PawSession
from tm1_migration.inventory.cache import DiskCache, Inventory
from tm1_migration.tm1.client import Tm1Client

from fake_tm1 import FakeTm1, model


def make_conn(conn_id: str, db: str) -> Connection:
    return Connection(id=conn_id, name=conn_id, pa_host="https://pa.example.com/", tenant_id="TEN",
                      databases=[db], api_path="/api/{tenant}/v1")


def make_inventory(fake: FakeTm1, tmp_path, conn_id: str, db: str) -> Inventory:
    conn = make_conn(conn_id, db)
    sess = PawSession(conn, key_provider=lambda _id: "key", transport=fake.transport())
    client = Tm1Client(sess, conn.tm1_base(db))
    return Inventory(client, DiskCache(tmp_path / "cache", conn_id, db))


@pytest.fixture
def source_fake() -> FakeTm1:
    return FakeTm1(model())


@pytest.fixture
def target_fake() -> FakeTm1:
    m = model()
    # Target differs: Sales rules changed, a Product element only on Target, no Default view, no E-Sales Export
    m["cubes"]["Sales"]["rules"] = "SKIPCHECK;\n['Revenue'] = N: ['Units'] * 2;\nFEEDERS;\n"
    m["dims"]["Product"]["Product"]["elements"]["P9"] = "Numeric"
    m["views"] = {}
    del m["processes"]["E-Sales Export"]
    m["cubes"]["Price"]["dims"] = ["Measure", "Product"]
    m["version"] = "12.5.0"
    return FakeTm1(m)


@pytest.fixture
def src_inv(source_fake, tmp_path) -> Inventory:
    return make_inventory(source_fake, tmp_path, "src", "SA")


@pytest.fixture
def tgt_inv(target_fake, tmp_path) -> Inventory:
    return make_inventory(target_fake, tmp_path, "tgt", "Demo")
