-- The dimension over the snapshot: dbt keeps the history, the surrogate key is numbered here (SSIS used IDENTITY).
select row_number() over (order by CustomerNo, dbt_valid_from) as CustomerKey,
       CustomerNo, Name, City, CountryName, Segment,
       dbt_valid_from as ValidFrom, dbt_valid_to as ValidTo,
       cast(case when dbt_valid_to is null then 1 else 0 end as bit) as IsCurrent
from {{ ref('dimcustomer_snapshot') }}
