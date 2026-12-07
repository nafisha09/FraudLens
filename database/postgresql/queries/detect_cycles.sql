-- Bind hops and condition as Psycopg parameters.
WITH RECURSIVE parameters AS (
    SELECT %(hops)s::integer AS target_hops, %(condition)s::text AS temporal_condition
),
cycles (hops, last_account, transaction_ids, account_ids, transaction_steps) AS (
    SELECT
        1,
        t.receiver_id,
        ARRAY[t.transaction_id],
        ARRAY[t.sender_id, t.receiver_id],
        ARRAY[t.step]
    FROM transactions AS t
    CROSS JOIN parameters AS p
    WHERE t.sender_id <> t.receiver_id
      AND p.target_hops BETWEEN 2 AND 5
      AND p.temporal_condition IN ('structural', 'non_decreasing', 'strictly_increasing')

    UNION ALL

    SELECT
        c.hops + 1,
        t.receiver_id,
        array_append(c.transaction_ids, t.transaction_id),
        array_append(c.account_ids, t.receiver_id),
        array_append(c.transaction_steps, t.step)
    FROM cycles AS c
    JOIN transactions AS t ON t.sender_id = c.last_account
    CROSS JOIN parameters AS p
    WHERE c.hops < p.target_hops
      -- Unique IDs make the smallest edge ID the only canonical starting point.
      AND t.transaction_id COLLATE "C" > c.transaction_ids[1] COLLATE "C"
      AND (
          (c.hops + 1 = p.target_hops AND t.receiver_id = c.account_ids[1])
          OR (c.hops + 1 < p.target_hops AND NOT (t.receiver_id = ANY(c.account_ids)))
      )
)
SELECT
    c.hops,
    p.temporal_condition AS condition,
    c.transaction_ids,
    c.account_ids,
    c.transaction_steps
FROM cycles AS c
CROSS JOIN parameters AS p
WHERE c.hops = p.target_hops
  AND CASE
      WHEN p.temporal_condition = 'structural' THEN TRUE
      ELSE EXISTS (
          -- Test all starting offsets. Each rotation has h-1 consecutive pairs;
          -- the last-to-first pair of that rotation is outside this range.
          SELECT 1
          FROM generate_series(0, c.hops - 1) AS rotation(start_index)
          WHERE NOT EXISTS (
              SELECT 1
              FROM generate_series(0, c.hops - 2) AS adjacency(pair_index)
              CROSS JOIN LATERAL (
                  SELECT
                      c.transaction_steps[mod(rotation.start_index + adjacency.pair_index, c.hops) + 1]
                          AS previous_step,
                      c.transaction_steps[mod(rotation.start_index + adjacency.pair_index + 1, c.hops) + 1]
                          AS next_step
              ) AS pair
              WHERE CASE p.temporal_condition
                  WHEN 'non_decreasing' THEN pair.next_step < pair.previous_step
                  WHEN 'strictly_increasing' THEN pair.next_step <= pair.previous_step
              END
          )
      )
  END;
