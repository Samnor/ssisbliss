-- the Conditional Split's default output. Amount arrives as decimal(38,7) and the SSIS load cut it to the
-- column's four decimals (75.5062620 -> 75.5062); CAST would round (75.5063): round(x, 4, 1) truncates.
select OrderId, LineNumber, CustomerNo, Sku, OrderDate, Quantity, cast(round(Amount, 4, 1) as decimal(19, 4)) as Amount,
       Currency
from {{ ref('salesline_all') }}
where not (Quantity <= 0 or Status = 'X')
