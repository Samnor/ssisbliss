select d.YearMonth, f.Account, sum(f.Amount) as Amount
from {{ ref('factgl') }} f
join {{ ref('dimdate') }} d on d.DateKey = f.DateKey
group by d.YearMonth, f.Account
