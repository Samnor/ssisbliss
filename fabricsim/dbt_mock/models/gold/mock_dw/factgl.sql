-- DW/Load_FactGL: delete the periods being loaded, insert them again, summed. A full rebuild gives the same.
select d.DateKey, g.Account, g.CostCenter, sum(g.Amount) as Amount
from {{ ref('glentry') }} g
join {{ ref('dimdate') }} d on d.Date = g.PostingDate
group by d.DateKey, g.Account, g.CostCenter
