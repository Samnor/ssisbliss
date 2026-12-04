"""ssisbliss migrate-dbt: a dbt project from an estate. SSIS expressions as T-SQL, Fabric's types, data flows as
SSIS saves them, and the mock estate translated end to end (its run on fabricsim gives the answer key's rows)."""
import json
import sys
from pathlib import Path

import pytest

from ssisbliss.ssis import cli, dbtgen
from ssisbliss.ssis.model import Package
from ssisbliss.ssis.ssisexpr import ExprError, fabric_type, to_tsql

CLIMB = Path(__file__).resolve().parents[1] / "climb"


@pytest.fixture(autouse=True)
def no_user_config(monkeypatch, tmp_path):
    monkeypatch.setenv("SSISBLISS_CONFIG", str(tmp_path / "no-user-config.toml"))
    monkeypatch.chdir(tmp_path)


def run(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("ssis, tsql", [
    ('UPPER(REPLACENULL(CountryCode, "SE"))', "UPPER(COALESCE(CountryCode, 'SE'))"),
    ('LOWER(TRIM(REPLACENULL(Email, "")))', "LOWER(TRIM(COALESCE(Email, '')))"),
    # a cast takes the operand right after it
    ('(DT_I4)((DT_WSTR,8)YEAR(d) + RIGHT("0" + (DT_WSTR,2)MONTH(d), 2))',
     "CAST((CAST(YEAR(d) AS varchar(32)) + RIGHT('0' + CAST(MONTH(d) AS varchar(8)), 2)) AS int)"),
    ('Qty > 0 ? "ok" : "no"', "CASE WHEN Qty > 0 THEN 'ok' ELSE 'no' END"),
    ("a == b", "CASE WHEN a = b THEN CAST(1 AS bit) ELSE CAST(0 AS bit) END"),      # a condition as a value
    ('DATEADD("dd", -1, GETDATE())', "DATEADD(dd, -1, GETDATE())"),
    ("NULL(DT_WSTR, 10)", "CAST(NULL AS varchar(40))"),
    ("a - (b - c)", "a - (b - c)"),
    ('"it\'s \\"x\\""', "'it''s \"x\"'"),
    ("[Unit Price] * 2", "[Unit Price] * 2"),
])
def test_ssis_expressions_as_tsql(ssis, tsql):
    assert to_tsql(ssis) == tsql


def test_conditions():
    assert to_tsql('Quantity <= 0 || Status == "X"', condition=True) == "Quantity <= 0 OR Status = 'X'"
    assert to_tsql("ISNULL(a) || (b == 1 && !(c < 2))", condition=True) == "a IS NULL OR (b = 1 AND NOT (c < 2))"
    assert to_tsql("IsActive", condition=True) == "IsActive = 1"


@pytest.mark.parametrize("ssis", ['TOKEN(a, ",", 2)', "@[User::From] + a", "a & 4", "#{Package\\x}"])
def test_what_has_no_tsql_is_refused(ssis):
    with pytest.raises(ExprError):
        to_tsql(ssis)


def test_fabric_types():
    # varchar counts bytes in UTF-8: room for four bytes a character
    assert fabric_type("nvarchar(100)") == "varchar(400)"
    assert fabric_type("nvarchar(max)") == "varchar(max)"
    assert fabric_type("nchar(3000)") == "varchar(8000)"
    assert fabric_type("datetime") == "datetime2(3)"
    assert fabric_type("datetime2(7)") == "datetime2(6)"
    assert fabric_type("money") == "decimal(19,4)"
    assert fabric_type("tinyint") == "smallint"
    assert fabric_type("decimal(19,4)") == "decimal(19,4)"


def test_create_table_columns_and_keys(tmp_path):
    (tmp_path / "DW" / "Tables").mkdir(parents=True)
    (tmp_path / "DW" / "Tables" / "x.sql").write_text(
        "CREATE TABLE [dbo].[DimX] (\n  [XKey] int IDENTITY(1,1) NOT NULL,\n  Code nvarchar(10) NOT NULL,\n"
        "  Amount decimal(19, 4) NULL,\n  Total AS (Amount * 2),\n  CONSTRAINT PK_X PRIMARY KEY CLUSTERED (XKey)\n);\n")
    t = dbtgen.read_tables(tmp_path)["dw.dbo.dimx"]
    assert t.name == "dbo.DimX"
    assert [(c.name, c.type, c.nullable, c.identity, c.key) for c in t.columns] == [
        ("XKey", "int", False, True, True), ("Code", "nvarchar(10)", False, False, False),
        ("Amount", "decimal(19,4)", True, False, False)]


# A data flow as SSIS saves it: lineage ids, paths, a replaced column, a conversion to a new column, a Lookup
# that fails on no match, and a destination that maps columns to other names.
_FLOW = r"""<?xml version="1.0"?>
<DTS:Executable xmlns:DTS="www.microsoft.com/SqlServer/Dts" DTS:refId="Package" DTS:ExecutableType="Microsoft.Package"
  DTS:ObjectName="Load_Fact" DTS:DTSID="{00000000-0000-0000-0000-000000000001}">
 <DTS:ConnectionManagers>
  <DTS:ConnectionManager DTS:refId="Package.ConnectionManagers[STG]" DTS:ObjectName="STG" DTS:CreationName="OLEDB"
    DTS:DTSID="{00000000-0000-0000-0000-000000000002}"><DTS:ObjectData><DTS:ConnectionManager
    DTS:ConnectionString="Data Source=.;Initial Catalog=STG;Provider=SQLNCLI11.1;Integrated Security=SSPI;"/>
  </DTS:ObjectData></DTS:ConnectionManager>
  <DTS:ConnectionManager DTS:refId="Package.ConnectionManagers[ODS]" DTS:ObjectName="ODS" DTS:CreationName="OLEDB"
    DTS:DTSID="{00000000-0000-0000-0000-000000000003}"><DTS:ObjectData><DTS:ConnectionManager
    DTS:ConnectionString="Data Source=.;Initial Catalog=ODS;Provider=SQLNCLI11.1;Integrated Security=SSPI;"/>
  </DTS:ObjectData></DTS:ConnectionManager>
 </DTS:ConnectionManagers>
 <DTS:Executables><DTS:Executable DTS:refId="Package\DFT" DTS:ExecutableType="Microsoft.Pipeline" DTS:ObjectName="DFT">
 <DTS:ObjectData><pipeline version="1"><components>
  <component refId="Package\DFT\Src" componentClassID="Microsoft.OLEDBSource" name="Src">
   <properties><property name="AccessMode">0</property><property name="OpenRowset">[dbo].[Orders]</property></properties>
   <connections><connection refId="Package\DFT\Src.Connections[OleDbConnection]" name="OleDbConnection"
     connectionManagerID="Package.ConnectionManagers[STG]" connectionManagerRefId="Package.ConnectionManagers[STG]"/></connections>
   <outputs><output refId="Package\DFT\Src.Outputs[OLE DB Source Output]" name="OLE DB Source Output"><outputColumns>
     <outputColumn refId="Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Id]" lineageId="Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Id]" name="Id"/>
     <outputColumn refId="Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Code]" lineageId="Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Code]" name="Code"/>
     <outputColumn refId="Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Amount]" lineageId="Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Amount]" name="Amount"/>
     <outputColumn refId="Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Price]" lineageId="Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Price]" name="Price"/>
    </outputColumns></output>
    <output refId="Package\DFT\Src.Outputs[OLE DB Source Error Output]" name="OLE DB Source Error Output" isErrorOut="true"><outputColumns>
     <outputColumn refId="Package\DFT\Src.Outputs[OLE DB Source Error Output].Columns[ErrorCode]" name="ErrorCode"/>
    </outputColumns></output></outputs>
  </component>
  <component refId="Package\DFT\Der" componentClassID="Microsoft.DerivedColumn" name="Der">
   <inputs><input refId="Package\DFT\Der.Inputs[Derived Column Input]" name="Derived Column Input"><inputColumns>
     <inputColumn refId="Package\DFT\Der.Inputs[Derived Column Input].Columns[Code]" cachedName="Code" usageType="readWrite"
       lineageId="Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Code]"><properties>
       <property name="Expression">UPPER(#{Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Code]})</property>
       <property name="FriendlyExpression">UPPER(Code)</property></properties></inputColumn>
   </inputColumns></input></inputs>
   <outputs><output refId="Package\DFT\Der.Outputs[Derived Column Output]" name="Derived Column Output"><outputColumns>
     <outputColumn refId="Package\DFT\Der.Outputs[Derived Column Output].Columns[Flag]" lineageId="Package\DFT\Der.Outputs[Derived Column Output].Columns[Flag]" name="Flag"><properties>
       <property name="Expression">#{Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Amount]} &gt; 100</property>
       <property name="FriendlyExpression">Amount &gt; 100</property></properties></outputColumn>
    </outputColumns></output></outputs>
  </component>
  <component refId="Package\DFT\Conv" componentClassID="Microsoft.DataConvert" name="Conv">
   <outputs><output refId="Package\DFT\Conv.Outputs[Data Conversion Output]" name="Data Conversion Output"><outputColumns>
     <outputColumn refId="Package\DFT\Conv.Outputs[Data Conversion Output].Columns[Copy of Price]" lineageId="Package\DFT\Conv.Outputs[Data Conversion Output].Columns[Copy of Price]"
       name="Copy of Price" dataType="numeric" precision="10" scale="2"><properties>
       <property name="SourceInputColumnLineageID">Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Price]</property></properties></outputColumn>
    </outputColumns></output></outputs>
  </component>
  <component refId="Package\DFT\Lkp" componentClassID="Microsoft.Lookup" name="Lkp">
   <properties><property name="SqlCommand">SELECT Code, Region FROM dbo.Regions</property><property name="NoMatchBehavior">0</property></properties>
   <connections><connection refId="Package\DFT\Lkp.Connections[OleDbConnection]" name="OleDbConnection"
     connectionManagerID="Package.ConnectionManagers[STG]" connectionManagerRefId="Package.ConnectionManagers[STG]"/></connections>
   <inputs><input refId="Package\DFT\Lkp.Inputs[Lookup Input]" name="Lookup Input"><inputColumns>
     <inputColumn refId="Package\DFT\Lkp.Inputs[Lookup Input].Columns[Code]" cachedName="Code"
       lineageId="Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Code]"><properties>
       <property name="JoinToReferenceColumn">Code</property></properties></inputColumn>
   </inputColumns></input></inputs>
   <outputs><output refId="Package\DFT\Lkp.Outputs[Lookup Match Output]" name="Lookup Match Output"><outputColumns>
     <outputColumn refId="Package\DFT\Lkp.Outputs[Lookup Match Output].Columns[Region]" lineageId="Package\DFT\Lkp.Outputs[Lookup Match Output].Columns[Region]" name="Region"><properties>
       <property name="CopyFromReferenceColumn">Region</property></properties></outputColumn>
    </outputColumns></output>
    <output refId="Package\DFT\Lkp.Outputs[Lookup No Match Output]" name="Lookup No Match Output"/></outputs>
  </component>
  <component refId="Package\DFT\Dst" componentClassID="Microsoft.OLEDBDestination" name="Dst">
   <properties><property name="AccessMode">3</property><property name="OpenRowset">[dbo].[Fact]</property></properties>
   <connections><connection refId="Package\DFT\Dst.Connections[OleDbConnection]" name="OleDbConnection"
     connectionManagerID="Package.ConnectionManagers[ODS]" connectionManagerRefId="Package.ConnectionManagers[ODS]"/></connections>
   <inputs><input refId="Package\DFT\Dst.Inputs[OLE DB Destination Input]" name="OLE DB Destination Input"><inputColumns>
     <inputColumn cachedName="Id" lineageId="Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Id]" externalMetadataColumnId="Package\DFT\Dst.Inputs[OLE DB Destination Input].ExternalColumns[Id]"/>
     <inputColumn cachedName="Code" lineageId="Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Code]" externalMetadataColumnId="Package\DFT\Dst.Inputs[OLE DB Destination Input].ExternalColumns[Code]"/>
     <inputColumn cachedName="Amount" lineageId="Package\DFT\Src.Outputs[OLE DB Source Output].Columns[Amount]" externalMetadataColumnId="Package\DFT\Dst.Inputs[OLE DB Destination Input].ExternalColumns[Amount]"/>
     <inputColumn cachedName="Copy of Price" lineageId="Package\DFT\Conv.Outputs[Data Conversion Output].Columns[Copy of Price]" externalMetadataColumnId="Package\DFT\Dst.Inputs[OLE DB Destination Input].ExternalColumns[UnitPrice]"/>
     <inputColumn cachedName="Flag" lineageId="Package\DFT\Der.Outputs[Derived Column Output].Columns[Flag]" externalMetadataColumnId="Package\DFT\Dst.Inputs[OLE DB Destination Input].ExternalColumns[IsBig]"/>
     <inputColumn cachedName="Region" lineageId="Package\DFT\Lkp.Outputs[Lookup Match Output].Columns[Region]" externalMetadataColumnId="Package\DFT\Dst.Inputs[OLE DB Destination Input].ExternalColumns[Region]"/>
    </inputColumns><externalMetadataColumns>
     <externalMetadataColumn refId="Package\DFT\Dst.Inputs[OLE DB Destination Input].ExternalColumns[Id]" name="Id"/>
     <externalMetadataColumn refId="Package\DFT\Dst.Inputs[OLE DB Destination Input].ExternalColumns[Code]" name="Code"/>
     <externalMetadataColumn refId="Package\DFT\Dst.Inputs[OLE DB Destination Input].ExternalColumns[Amount]" name="Amount"/>
     <externalMetadataColumn refId="Package\DFT\Dst.Inputs[OLE DB Destination Input].ExternalColumns[UnitPrice]" name="UnitPrice"/>
     <externalMetadataColumn refId="Package\DFT\Dst.Inputs[OLE DB Destination Input].ExternalColumns[IsBig]" name="IsBig"/>
     <externalMetadataColumn refId="Package\DFT\Dst.Inputs[OLE DB Destination Input].ExternalColumns[Region]" name="Region"/>
    </externalMetadataColumns></input></inputs>
  </component>
 </components><paths>
  <path refId="Package\DFT.Paths[a]" name="a" startId="Package\DFT\Src.Outputs[OLE DB Source Output]" endId="Package\DFT\Der.Inputs[Derived Column Input]"/>
  <path refId="Package\DFT.Paths[b]" name="b" startId="Package\DFT\Der.Outputs[Derived Column Output]" endId="Package\DFT\Conv.Inputs[Data Conversion Input]"/>
  <path refId="Package\DFT.Paths[c]" name="c" startId="Package\DFT\Conv.Outputs[Data Conversion Output]" endId="Package\DFT\Lkp.Inputs[Lookup Input]"/>
  <path refId="Package\DFT.Paths[d]" name="d" startId="Package\DFT\Lkp.Outputs[Lookup Match Output]" endId="Package\DFT\Dst.Inputs[OLE DB Destination Input]"/>
 </paths></pipeline></DTS:ObjectData></DTS:Executable></DTS:Executables>
</DTS:Executable>
"""


def test_a_data_flow_as_ssis_saves_it():
    packages = {"ODS/Load_Fact.dtsx": Package.parse(_FLOW.encode())}
    (load,) = dbtgen.collect_loads(packages, {})["ods.dbo.fact"]
    doc = {"tables": [{"source": "stg.dbo.orders", "target": "lh.dbo.orders", "dbt": {"source": "x"}},
                      {"source": "stg.dbo.regions", "target": "lh.dbo.regions", "dbt": {"source": "x"}}]}
    table = dbtgen.Table("dbo.Fact", [dbtgen.Column("Id", "int", False), dbtgen.Column("Code", "nvarchar(10)"),
                                      dbtgen.Column("Amount", "decimal(19,4)"), dbtgen.Column("UnitPrice", "decimal(10,2)"),
                                      dbtgen.Column("IsBig", "bit"), dbtgen.Column("Region", "varchar(20)")])
    m = dbtgen.Model("ods.dbo.fact", "fact", "models/silver/ods/fact.sql")
    resolve = dbtgen.Resolver(doc, {}, {})
    dbtgen.flow_model(m, load, dbtgen.Renderer(resolve, m, load.db), table, {})
    sql = m.sql
    assert "FROM {{ source('stg', 'orders') }}" in sql
    assert "UPPER(Code) as Code" in sql                                     # a replaced column
    assert "CASE WHEN Amount > 100 THEN CAST(1 AS bit)" in sql and "as Flag" in sql
    assert "cast(Price as decimal(10,2)) as [Copy of Price]" in sql           # converted into a new column
    assert "\n    join (" in sql and "left join" not in sql                 # no match failed the load
    assert "FROM {{ source('stg', 'regions') }}" in sql
    assert "[Copy of Price] as UnitPrice" in sql and "Flag as IsBig" in sql  # the destination's mapping
    assert "cast(round(Amount, 4, 1) as decimal(19,4)) as Amount" in sql     # SSIS cuts decimals
    assert any("failed the load when a row had no match" in n for n in m.notes)
    assert not m.todo


@pytest.fixture(scope="module")
def mock(tmp_path_factory):
    if not CLIMB.is_dir():
        pytest.skip("climb/ is only in the repository")
    sys.path.insert(0, str(CLIMB))
    import mockestate as M
    return M.build(tmp_path_factory.mktemp("mock"), M.LAB)


def test_the_mock_estate_as_a_dbt_project(capsys, mock, tmp_path):
    out = tmp_path / "dbt"
    args = ["migrate-dbt", "--dir", str(mock / "ssis"), "--sql", str(mock / "sql"), "--map", "MOCK_DW_ARCHIVE=gold/history",
            "--out", str(out), "--name", "mock_estate"]
    code, doc = run(capsys, *args)
    assert code == 0, doc
    status = {m["model"]: m["status"] for m in doc["models"]}
    assert "draft" not in status.values(), [m for m in doc["models"] if m["status"] == "draft"]
    assert len(status) == 16           # 15 tables in silver and gold, and the snapshot under the dimension
    files = {p.relative_to(out).as_posix(): p.read_text() for p in out.rglob("*") if p.is_file()}
    sources = files["models/sources.yml"]
    # the staging copies are followed to what they copy; the typed price file is not a copy
    assert "name: mock_landing" in sources and "identifier: Customer" in sources
    assert "name: mock_stage" in sources and "identifier: Price" in sources and "identifier: Customer" in \
        sources.split("name: mock_stage")[0]
    assert "name: mock_dw_archive" in sources and "schema: history" in sources
    salesline = files["models/silver/mock_ods/salesline.sql"]
    assert "cast(round(Amount, 4, 1) as decimal(19,4)) as Amount" in salesline
    assert "where case when Quantity <= 0 OR Status = 'X' then 1 else 0 end = 0" in salesline
    assert "where case when Quantity <= 0 OR Status = 'X' then 1 else 0 end = 1" in \
        files["models/silver/mock_ods/saleslinereject.sql"]
    customer = files["models/silver/mock_ods/customer.sql"]
    assert customer.count("left join (") == 2                                 # Lookups that ignore no match
    product = files["models/silver/mock_ods/product.sql"]
    assert "tmp_p as (" in product and "FROM tmp_p AS p" in product           # SELECT ... INTO #p
    dimdate = files["models/gold/mock_dw/dimdate.sql"]
    assert "FROM sys.all_objects" not in dimdate and "FROM ({{ ssisbliss_rows() }}) AS a" in dimdate
    assert "FORMAT(DATEADD(DAY, i, '2020-01-01'), 'yyyyMMdd')" in dimdate      # a Warehouse runs FORMAT
    assert "WAREHOUSE:" not in dimdate                                        # nothing it would not run
    assert "macros/ssisbliss_rows.sql" in files
    dimproduct = files["models/gold/mock_dw/dimproduct.sql"]
    assert "materialized='incremental'" in dimproduct and "unique_key='Sku'" in dimproduct
    assert "{% if is_incremental() %}" in dimproduct
    snap = files["snapshots/gold/mock_dw/dimcustomer_snapshot.sql"]
    assert "{% snapshot dimcustomer_snapshot %}" in snap and "strategy='check'" in snap
    assert "unique_key='CustomerNo'" in snap and "FROM {{ ref('customer') }} AS s" in snap
    dimcustomer = files["models/gold/mock_dw/dimcustomer.sql"]
    assert "cast(dbt_valid_from as datetime2(0)) as ValidFrom" in dimcustomer
    assert "cast(case when dbt_valid_to is null then 1 else 0 end as bit) as IsCurrent" in dimcustomer
    assert "{{ source('mock_dw_archive', 'factsaleshistory') }}" in files["models/gold/mock_mart_sales/saleshistory.sql"]
    assert "- unique" in files["models/gold/mock_dw/_tests.yml"]
    assert "+database: wh_silver" in files["dbt_project.yml"] and "+schema: mock_mart_sales" in files["dbt_project.yml"]
    assert "fabricsim:" in files["profiles.yml"]

    code, doc = run(capsys, *args)                                             # a folder with files is refused
    assert code == 2 and "--force" in doc["error"]
    code, doc = run(capsys, *args, "--force")
    assert code == 0


def test_the_packages_ssis_saved_give_the_same_project(capsys, mock, tmp_path):
    """lab/mock-packages: the mock estate's packages as the SSIS object model built and saved them in the lab
    (lab.py mock), with lineage ids, paths and column mappings. They give the project the mock's files give."""
    saved = Path(__file__).resolve().parents[1] / "lab" / "mock-packages"
    if not saved.is_dir():
        pytest.skip("lab/mock-packages is only in the repository")
    projects = {}
    for name, folder in (("files", mock / "ssis"), ("saved", saved)):
        out = tmp_path / name
        code, doc = run(capsys, "migrate-dbt", "--dir", str(folder), "--sql", str(mock / "sql"),
                        "--map", "MOCK_DW_ARCHIVE=gold/history", "--out", str(out), "--name", "mock_estate")
        assert code == 0, doc
        projects[name] = {p.relative_to(out).as_posix(): p.read_text() for p in out.rglob("*") if p.is_file()}
    assert projects["saved"] == projects["files"]


def test_names_with_spaces_and_keys_from_sequences(tmp_path):
    from ssisbliss.ssis import layers
    (tmp_path / "DW").mkdir()
    (tmp_path / "DW" / "t.sql").write_text(
        "CREATE TABLE [Dimension].[Payment Method] (\n"
        "  [Payment Method Key] INT DEFAULT (NEXT VALUE FOR [Sequences].[PaymentMethodKey]) NOT NULL -- 1, 2\n"
        ", [Payment Method] NVARCHAR (50) NOT NULL\n"
        ", CONSTRAINT [PK] PRIMARY KEY CLUSTERED ([Payment Method Key] ASC));")
    (t,) = dbtgen.read_tables(tmp_path).values()
    assert t.name == "Dimension.Payment Method"
    assert [(c.name, c.type, c.identity, c.key) for c in t.columns] == [
        ("Payment Method Key", "INT", True, True), ("Payment Method", "NVARCHAR(50)", False, False)]
    assert t.columns[0].numbered == "numbered by the sequence Sequences.PaymentMethodKey"
    assert layers.dbt_name("payment method") == "payment_method"
    assert fabric_type("sys.geography") == fabric_type("geometry") == "varbinary(max)"
