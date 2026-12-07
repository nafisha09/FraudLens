-- Bind hops and condition as Psycopg parameters. Each transaction is a directed edge.
WITH RECURSIVE parameters AS (
    SELECT %(hops)s::integer AS target_hops, %(condition)s::text AS temporal_condition
),
chains (hops, last_account, last_step, transaction_ids, account_ids, transaction_steps) AS (
    SELECT
        1,
        t.receiver_id,
        t.step,
        ARRAY[t.transaction_id],
        ARRAY[t.sender_id, t.receiver_id],
        ARRAY[t.step]
    FROM transactions AS t
    CROSS JOIN parameters AS p
    WHERE t.sender_id <> t.receiver_id
      AND p.target_hops BETWEEN 2 AND 5
      AND p.temporal_condition IN ('structural', 'non_decreasing', 'strictly_increasing')

    UNION ALL

    -- Expand through outgoing transactions. The planner can use the sender index.
    -- Keeping the ordered edge IDs preserves distinct paths using parallel edges.
    SELECT
        c.hops + 1,
        t.receiver_id,
        t.step,
        array_append(c.transaction_ids, t.transaction_id),
        array_append(c.account_ids, t.receiver_id),
        array_append(c.transaction_steps, t.step)
    FROM chains AS c
    JOIN transactions AS t ON t.sender_id = c.last_account
    CROSS JOIN parameters AS p
    WHERE c.hops < p.target_hops
      AND NOT (t.receiver_id = ANY(c.account_ids))
      AND CASE p.temporal_condition
              WHEN 'structural' THEN TRUE
              WHEN 'non_decreasing' THEN t.step >= c.last_step
              WHEN 'strictly_increasing' THEN t.step > c.last_step
              ELSE FALSE
          END
)
-- The runner sorts the decoded arrays using the reference's string ordering.
SELECT
    c.hops,
    p.temporal_condition AS condition,
    c.transaction_ids,
    c.account_ids,
    c.transaction_steps
FROM chains AS c
CROSS JOIN parameters AS p
WHERE c.hops = p.target_hops;
