// Run in the neo4j user database after approval.
// Both uniqueness constraints are supported in Community Edition and create range indexes.
CREATE CONSTRAINT account_account_id_unique IF NOT EXISTS
FOR (account:Account)
REQUIRE account.account_id IS UNIQUE;

CREATE CONSTRAINT transferred_to_transaction_id_unique IF NOT EXISTS
FOR ()-[transaction:TRANSFERRED_TO]-()
REQUIRE transaction.transaction_id IS UNIQUE;
