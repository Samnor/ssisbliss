select d.YearMonth, sum(f.Amount) as Amount, count(distinct f.OrderId) as Orders
from {{ ref('factsales') }} f
join {{ ref('dimdate') }} d on d.DateKey = f.DateKey
group by d.YearMonth
