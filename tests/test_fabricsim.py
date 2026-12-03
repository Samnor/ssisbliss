"""fabricsim: the types a Copy activity gives a SQL Server column in Delta, and the endpoint's types for Delta."""
import importlib.util
from pathlib import Path

import pytest

pa = pytest.importorskip("pyarrow")
SIM = Path(__file__).resolve().parents[1] / "fabricsim" / "sim.py"
if not SIM.exists():
    pytest.skip("fabricsim/ is only in the repository", allow_module_level=True)
spec = importlib.util.spec_from_file_location("fabricsim_sim", SIM)
sim = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sim)


@pytest.mark.parametrize("column, endpoint", [
    ("Name nvarchar(100) NOT NULL", f"varchar(8000) COLLATE {sim.FABRIC}"),
    ("RowGuid uniqueidentifier NOT NULL", f"varchar(8000) COLLATE {sim.FABRIC}"),
    ("ModifiedAt datetime NOT NULL", "datetime2(6)"),
    ("OrderDate datetime2(7) NOT NULL", "datetime2(6)"),
    ("Amount decimal(38,10) NOT NULL", "decimal(38,10)"),
    ("ListPrice money NOT NULL", "decimal(19,4)"),
    ("Month tinyint NOT NULL", "smallint"),
    ("Discontinued bit NOT NULL", "bit"),
    ("PostingDate date NOT NULL", "date"),
    ("EntryId bigint NOT NULL", "bigint"),
])
def test_sql_server_to_delta_to_the_endpoint(column, endpoint):
    assert sim.endpoint_type(sim.delta_type(column)) == endpoint
    # the endpoint over Delta gives what the shortcut without Delta gives
    assert sim.endpoint_type(sim.delta_type(column)) == sim.lakehouse_type(column).replace("tinyint", "smallint")
