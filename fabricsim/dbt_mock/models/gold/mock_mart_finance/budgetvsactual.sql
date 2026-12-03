-- MART_FINANCE/Budget_vs_Actual reads silver, not the core warehouse (finding bypasses_core): kept as it is.
select g.Account, sum(g.Amount) as Actual
from {{ ref('glentry') }} g
where year(g.PostingDate) = year(getdate())
group by g.Account
