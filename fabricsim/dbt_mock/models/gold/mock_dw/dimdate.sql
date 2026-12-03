-- DW/Load_DimDate generated 4018 days from sys.all_objects, which a Fabric Warehouse does not let a query read;
-- the numbers come from VALUES instead, and FORMAT is replaced by CONVERT styles.
with d as (select v from (values (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)) t(v)),
n as (select a.v + 10 * b.v + 100 * c.v + 1000 * e.v as i from d a cross join d b cross join d c cross join d e),
days as (select cast(dateadd(day, i, cast('2020-01-01' as date)) as date) as Date from n where i < 4018)
select cast(convert(char(8), Date, 112) as int) as DateKey,
       Date,
       cast(year(Date) as smallint) as Year,
       cast(month(Date) as smallint) as Month,
       convert(char(7), Date, 126) as YearMonth
from days
