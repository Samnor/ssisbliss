-- ODS/Clean_GL runs dbo.usp_Clean_GL: deduplicate by EntryId, clean the account and cost center.
with d as (
    select EntryId, Account, CostCenter, PostingDate, Amount, Text,
           row_number() over (partition by EntryId order by PostingDate desc) as rn
    from {{ source('mock_landing', 'glentry') }}
)
select EntryId, upper(ltrim(rtrim(Account))) as Account, coalesce(CostCenter, 'NONE') as CostCenter,
       PostingDate, Amount, Text
from d
where rn = 1
