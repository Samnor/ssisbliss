-- ODS/Clean_Customer: a data flow. Derived Column (TRIM, UPPER(REPLACENULL), LOWER(TRIM(REPLACENULL))), then
-- two full-cache Lookups that ignore a missing match. The Script task mails the data steward: not a load.
with c as (
    select CustomerNo,
           trim(Name) as Name,
           City,
           upper(coalesce(CountryCode, 'SE')) as CountryCode,
           lower(trim(coalesce(Email, ''))) as Email
    from {{ source('mock_landing', 'customer') }}
),
country as (
    select CountryCode, Name as CountryName from {{ source('mock_landing', 'country') }}
),
segment as (
    select CustomerNo, max(Segment) as Segment from {{ source('mock_landing', 'contact') }} group by CustomerNo
)
select c.CustomerNo, c.Name, c.City, c.CountryCode, k.CountryName, c.Email, s.Segment
from c
left join country k on k.CountryCode = c.CountryCode
left join segment s on s.CustomerNo = c.CustomerNo
