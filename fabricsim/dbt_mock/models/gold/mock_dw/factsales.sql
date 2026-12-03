-- DW/Load_FactSales: two Lookups that ignore a missing match, then REPLACENULL(key, -1) for unknown members.
select year(s.OrderDate) * 10000 + month(s.OrderDate) * 100 + day(s.OrderDate) as DateKey,
       coalesce(c.CustomerKey, -1) as CustomerKey,
       coalesce(p.ProductKey, -1) as ProductKey,
       s.OrderId, s.LineNumber, s.Quantity, s.Amount
from {{ ref('salesline') }} s
left join {{ ref('dimcustomer') }} c on c.CustomerNo = s.CustomerNo and c.IsCurrent = 1
left join {{ ref('dimproduct') }} p on p.Sku = s.Sku
