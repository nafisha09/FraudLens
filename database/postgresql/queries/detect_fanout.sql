-- One array per sender. DISTINCT removes repeated recipients and retains self-transfers.
WITH outgoing AS (
    SELECT sender_id AS sender, array_agg(DISTINCT receiver_id) AS recipient_ids
    FROM transactions
    GROUP BY sender_id
)
SELECT %(threshold)s::integer AS minimum_distinct_recipients,
       sender, cardinality(recipient_ids) AS recipient_count, recipient_ids
FROM outgoing
WHERE cardinality(recipient_ids) >= %(threshold)s::integer;
