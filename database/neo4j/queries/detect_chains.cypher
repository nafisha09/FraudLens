CYPHER 25
// Render the exact quantifier from the validated hop length.
// ACYCLIC rejects repeated nodes, including any self-transfer.
MATCH chain = ACYCLIC (:Account)-[:TRANSFERRED_TO]->{{HOPS}}(:Account)
WITH nodes(chain) AS accounts, relationships(chain) AS transfers
WHERE all(account IN accounts WHERE account:Account)
WITH accounts, transfers, [transfer IN transfers | transfer.step] AS steps
WHERE CASE $condition
    WHEN 'structural' THEN true
    WHEN 'non_decreasing' THEN all(i IN range(1, size(steps) - 1) WHERE steps[i] >= steps[i - 1])
    WHEN 'strictly_increasing' THEN all(i IN range(1, size(steps) - 1) WHERE steps[i] > steps[i - 1])
    ELSE false
END
// Each path remains a separate result. Use the shared Python ordering for export.
RETURN size(transfers) AS hops,
       $condition AS condition,
       [transfer IN transfers | transfer.transaction_id] AS transaction_ids,
       [account IN accounts | account.account_id] AS account_ids,
       steps AS transaction_steps
