// Collect the complete recipient set, including the sender when it has a self-transfer.
MATCH (sender:Account)-[:TRANSFERRED_TO]->(receiver:Account)
WITH sender.account_id AS sender_id, collect(DISTINCT receiver.account_id) AS recipient_ids
WHERE size(recipient_ids) >= $threshold
RETURN $threshold AS minimum_distinct_recipients, sender_id AS sender,
       size(recipient_ids) AS recipient_count, recipient_ids
