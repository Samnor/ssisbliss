-- DW/Load_DimProduct: MERGE on Sku (type 1). New SKUs get the next keys; known SKUs keep theirs.
{{ config(materialized='incremental', unique_key='Sku') }}
with s as (
    select Sku, Name, Category, CurrentPrice from {{ ref('product') }}
)
{% if is_incremental() %}
select coalesce(t.ProductKey,
                (select coalesce(max(ProductKey), 0) from {{ this }})
                + row_number() over (partition by case when t.ProductKey is null then 1 else 0 end order by s.Sku))
         as ProductKey,
       s.Sku, s.Name, s.Category, s.CurrentPrice
from s left join {{ this }} t on t.Sku = s.Sku
{% else %}
select row_number() over (order by s.Sku) as ProductKey, s.Sku, s.Name, s.Category, s.CurrentPrice
from s
{% endif %}
