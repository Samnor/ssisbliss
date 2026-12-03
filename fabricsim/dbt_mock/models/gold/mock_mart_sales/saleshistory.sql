-- MART_SALES/Sales_History also reads the archive, loaded once into gold.history
select y as Year, sum(a) as Amount
from (
    select d.Year as y, f.Amount as a
    from {{ ref('factsales') }} f join {{ ref('dimdate') }} d on d.DateKey = f.DateKey
    union all
    select h.DateKey / 10000, h.Amount from {{ source('history', 'factsaleshistory') }} h
) x
group by y
