// No standalone indexes are needed for the initial graph schema.
// account_account_id_unique backs indexed lookups of :Account(account_id).
// transferred_to_transaction_id_unique backs indexed lookups of
// :TRANSFERRED_TO(transaction_id).
// Relationships already connect their sender and receiver nodes.
