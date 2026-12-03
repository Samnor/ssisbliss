-- the Conditional Split's output "Rejected": Quantity <= 0 || Status == "X"
select OrderId, LineNumber, Status, Quantity
from {{ ref('salesline_all') }}
where Quantity <= 0 or Status = 'X'
