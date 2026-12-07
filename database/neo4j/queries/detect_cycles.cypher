CYPHER 25
// A closed path repeats its starting node. Check uniqueness on the first h nodes.
MATCH cycle = (start:Account)-[:TRANSFERRED_TO]->{{HOPS}}(finish:Account)
WHERE finish = start
WITH nodes(cycle) AS accounts, relationships(cycle) AS transfers
WITH accounts, transfers, size(transfers) AS hops,
     [transfer IN transfers | transfer.transaction_id] AS ids,
     [transfer IN transfers | transfer.step] AS steps
WHERE all(i IN range(0, hops - 1) WHERE accounts[i]:Account
          AND single(j IN range(0, hops - 1) WHERE accounts[j] = accounts[i]))
  // Unique transaction IDs identify the smallest rotation by its first edge.
  AND all(i IN range(1, hops - 1) WHERE ids[0] < ids[i])
  AND CASE $condition
      WHEN 'structural' THEN true
      WHEN 'non_decreasing' THEN any(start_index IN range(0, hops - 1) WHERE
          all(i IN range(0, hops - 2) WHERE steps[(start_index + i) % hops] <= steps[(start_index + i + 1) % hops]))
      WHEN 'strictly_increasing' THEN any(start_index IN range(0, hops - 1) WHERE
          all(i IN range(0, hops - 2) WHERE steps[(start_index + i) % hops] < steps[(start_index + i + 1) % hops]))
      ELSE false
  END
RETURN hops, $condition AS condition, ids AS transaction_ids,
       [account IN accounts | account.account_id] AS account_ids, steps AS transaction_steps
