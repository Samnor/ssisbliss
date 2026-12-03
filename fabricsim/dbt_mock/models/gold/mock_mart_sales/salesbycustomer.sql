-- MART_SALES/Sales_ByCustomer: an Aggregate component
select CustomerKey, sum(Amount) as Amount
from {{ ref('factsales') }}
group by CustomerKey
