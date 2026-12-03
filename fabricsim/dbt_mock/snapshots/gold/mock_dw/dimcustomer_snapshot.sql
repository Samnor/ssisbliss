{# DW/Load_DimCustomer runs dbo.usp_Load_DimCustomer, a hand-written SCD type 2 on Name, City and Segment. #}
{% snapshot dimcustomer_snapshot %}
{{ config(target_database='wh_gold', target_schema='snapshots', unique_key='CustomerNo',
          strategy='check', check_cols=['Name', 'City', 'Segment']) }}
select CustomerNo, Name, City, CountryName, Segment from {{ ref('customer') }}
{% endsnapshot %}
