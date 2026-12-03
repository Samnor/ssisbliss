-- ODS/Clean_Product: SELECT ... INTO #p, then the latest price per SKU.
with p as (
    select Sku, Name, coalesce(Category, 'Unknown') as Category, ListPrice, Discontinued
    from {{ source('mock_landing', 'product') }}
    where Sku is not null
),
price as (
    select Sku, Price, ValidFrom from {{ source('mock_stage', 'price') }}
)
select p.Sku, p.Name, p.Category, p.ListPrice, pr.Price as CurrentPrice, p.Discontinued
from p
left join price pr
  on pr.Sku = p.Sku
 and pr.ValidFrom = (select max(x.ValidFrom) from price x where x.Sku = p.Sku)
