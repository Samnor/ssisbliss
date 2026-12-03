-- ODS/Clean_SalesOrder's source query; a Conditional Split then sends rejected rows to their own table.
{{ config(materialized='ephemeral') }}
select l.OrderId, l.LineNumber, c.CustomerNo, p.Sku, cast(o.OrderDate as date) as OrderDate,
       l.Quantity, l.Quantity * l.UnitPrice as Amount, o.Currency, o.Status
from {{ source('mock_landing', 'salesorderline') }} l
join {{ source('mock_landing', 'salesorder') }} o on o.OrderId = l.OrderId
left join {{ source('mock_landing', 'customer') }} c on c.CustomerId = o.CustomerId
left join {{ source('mock_landing', 'product') }} p on p.ProductId = l.ProductId
