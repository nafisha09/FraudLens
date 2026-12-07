# Neo4j graph schema

The target is the `neo4j` user database on Neo4j DBMS 2026.10.2. The prepared development CSV contains 10,660 transactions and 20,685 distinct account identifiers across `nameOrig` and `nameDest`. The graph models those records as 10,660 directed relationships and 20,685 account nodes.

## Graph model

```mermaid
flowchart LR
    sender["Sender · Account<br/>account_id (STRING)"]
    receiver["Receiver · Account<br/>account_id (STRING)"]
    sender -->|"TRANSFERRED_TO · transaction_id"| receiver
```

Each distinct identifier maps to one `:Account` node. An account can be the source or destination of zero or more transactions. Each CSV row maps to one `:TRANSFERRED_TO` relationship directed from its sender to its receiver. The relationship type represents a transaction edge for all five categories. The `transaction_type` property preserves the category reported by PaySim or the synthetic generator.

Parallel transactions between the same pair of accounts use separate relationships with distinct `transaction_id` values. The endpoints carry the sender and receiver roles, and a single account can occupy both roles. A directed relationship can also link an account to itself.

## Data dictionary and CSV mapping

`Account.account_id` is a required `STRING` supplied by the distinct union of the sender and receiver columns. It has no inferred account-level attributes. The table below follows the actual CSV header.

| CSV field | Graph field | Type | Required for | Meaning |
| --- | --- | --- | --- | --- |
| `transaction_id` | `TRANSFERRED_TO.transaction_id` | `STRING` | Both sources | Stable identity of one transaction edge |
| `step` | `TRANSFERRED_TO.step` | `INTEGER` | Both sources | Positive discrete time step |
| `type` | `TRANSFERRED_TO.transaction_type` | `STRING` | Both sources | Recorded transaction category |
| `amount` | `TRANSFERRED_TO.amount` | Scaled `INTEGER` | Both sources | Finite, non-negative transaction amount in units of 0.01 |
| `nameOrig` | Start node's `Account.account_id` | `STRING` | Both sources | Sender identity |
| `oldbalanceOrg` | `TRANSFERRED_TO.sender_old_balance` | Scaled `INTEGER` | PaySim | Historical sender balance before the transaction |
| `newbalanceOrig` | `TRANSFERRED_TO.sender_new_balance` | Scaled `INTEGER` | PaySim | Historical sender balance after the transaction |
| `nameDest` | End node's `Account.account_id` | `STRING` | Both sources | Receiver identity |
| `oldbalanceDest` | `TRANSFERRED_TO.receiver_old_balance` | Scaled `INTEGER` | PaySim | Historical receiver balance before the transaction |
| `newbalanceDest` | `TRANSFERRED_TO.receiver_new_balance` | Scaled `INTEGER` | PaySim | Historical receiver balance after the transaction |
| `isFraud` | `TRANSFERRED_TO.is_fraud` | `INTEGER` | PaySim | Reported fraud label, 0 or 1 |
| `isFlaggedFraud` | `TRANSFERRED_TO.is_flagged_fraud` | `INTEGER` | PaySim | Reported flagged-fraud label, 0 or 1 |
| `data_source` | `TRANSFERRED_TO.data_source` | `STRING` | Both sources | `paysim` or `synthetic` |

Strings preserve identifiers with prefixes and leading zeros and retain category spelling. Integer properties store discrete steps and numeric label codes.

## Exact monetary representation

A read-only scan parsed the five monetary columns of `paysim_10000_augmented.csv` with Python `Decimal`. All 50,660 populated monetary values were finite and had at most two decimal places in the source. The four balance columns each had 660 intentional blanks. The largest absolute monetary value was `132801518.92` in `oldbalanceDest`. Converting to binary64 would change the exact decimal value of 10,233 of 10,660 amounts.

Store each populated value as the integer number of 0.01 dataset units. For example, `132801518.92` becomes `13280151892`. The largest observed scaled magnitude fits in Neo4j's signed 64-bit `INTEGER` range. PostgreSQL's `NUMERIC` stores the original decimal value directly. Cypher's 64-bit `FLOAT` would approximate many of these values. [Neo4j property types and ranges](https://neo4j.com/docs/cypher-manual/current/values-and-types/property-structural-constructed/) · [PostgreSQL 17 numeric types](https://www.postgresql.org/docs/17/datatype-numeric.html)

The future importer must parse the CSV text exactly and check that multiplication by 100 yields an integer within the signed 64-bit range before storing it. Reject unrepresentable values instead of rounding or truncating. A future dataset with finer resolution would need a documented change to the common scale or another exact representation. Aggregate results also need to fit the integer range, even when individual values fit.

For cross-engine comparisons, keep the same source values and translate monetary thresholds into exact scaled integers for Neo4j. Decode Neo4j monetary results with exact decimal division by 100 when comparing them with PostgreSQL results. The representation preserves numeric values and may discard CSV formatting details such as trailing zeros.

## Constraints and indexes

| Constraint in `schema.cypher` | Scope | Purpose |
| --- | --- | --- |
| `account_account_id_unique` | `Account.account_id` | Unique populated account identifiers and indexed account lookup |
| `transferred_to_transaction_id_unique` | `TRANSFERRED_TO.transaction_id` | Unique populated transaction identifiers and indexed edge lookup |

Neo4j Community Edition supports both node and relationship property uniqueness. The constraints apply to elements with the specified label or relationship type and a populated property. Existence, property type, and key constraints require Enterprise Edition, so this schema leaves required-property and type checks to the importer. [Neo4j edition differences](https://neo4j.com/docs/cypher-manual/current/introduction/cypher-neo4j/) · [Constraint syntax](https://neo4j.com/docs/cypher-manual/current/schema/syntax/)

Each uniqueness constraint creates a backing range index on the same property. `indexes.cypher` is intentionally comment-only. The initial design uses the account index to locate a node and follows its incoming or outgoing relationships for endpoint traversal. It requires no extra endpoint or provenance index. [Neo4j constraint-backed indexes](https://neo4j.com/docs/cypher-manual/current/schema/constraints/create-constraints/)

When the schema is approved, verify that both named constraints and their backing indexes target the intended label, type, and property. `IF NOT EXISTS` can skip a definition when an existing schema object conflicts. [Neo4j constraint syntax](https://neo4j.com/docs/cypher-manual/current/schema/syntax/)

## PostgreSQL comparison

| Aspect | PostgreSQL | Neo4j |
| --- | --- | --- |
| Account identity | `accounts` row keyed by `account_id` | `:Account` node with unique populated `account_id` |
| Transaction identity | `transactions` row keyed by `transaction_id` | `:TRANSFERRED_TO` relationship with unique populated `transaction_id` |
| Direction | `sender_id` and `receiver_id` foreign keys | Start and end nodes |
| Edge navigation | Sender and receiver indexes support joins | Directed relationships connect account nodes |
| Monetary values | Exact `NUMERIC` in source units | Signed 64-bit integers in units of 0.01 |
| Unavailable balances and labels | SQL `NULL` | Absent properties, read as `null` |
| Domain and presence rules | SQL column and check constraints | Validated by the importer |

The four synthetic balance properties and two synthetic fraud label properties must be absent. A missing property evaluates to `null` when read. A stored zero label retains the original PaySim meaning. Planted structures are controlled test cases and carry no observed fraud label. [Neo4j null handling](https://neo4j.com/docs/cypher-manual/current/values-and-types/working-with-null/)

## Importer responsibilities

- Validate the 13 CSV headers, nonblank account and transaction identifiers, and transaction ID uniqueness. Preserve the original identifiers and assign each endpoint the `Account` label with its required string ID.
- Create one directed relationship per transaction ID. Repeated endpoint pairs must remain distinct transactions. Validate source and destination against the corresponding CSV fields.
- Require a positive whole-number step and a finite, non-negative amount, including zero. Validate exact scaling and integer bounds for every available monetary value.
- Accept only `CASH_IN`, `CASH_OUT`, `DEBIT`, `PAYMENT`, and `TRANSFER` as transaction categories and `paysim` or `synthetic` as provenance.
- Require all four balance fields and both integer labels for PaySim rows. Each PaySim label must be 0 or 1. Require the six intentional blanks for synthetic rows and omit those properties from their relationships.
- Validate the prepared account namespace separation and reconcile imported account and relationship counts against the preparation report.

The model assumes account IDs are opaque identifiers and that balance properties describe historical transaction snapshots. Identical time steps leave relative order within a step unknown. The Cypher files define the schema only. Runtime acceptance has yet to be checked on the target DBMS.
