# PostgreSQL relational schema

The schema represents each prepared transaction as a directed edge from a sender account to a receiver account. It follows the 13-column header in `data/processed/augmented/paysim_10000_augmented.csv` and the field handling in `src/prepare_datasets.py`.

## Relations and keys

- `accounts(account_id)` has primary key `account_id`. Account rows represent the distinct identifiers observed in either endpoint column.
- `transactions(transaction_id, step, transaction_type, amount, sender_id, sender_old_balance, sender_new_balance, receiver_id, receiver_old_balance, receiver_new_balance, is_fraud, is_flagged_fraud, data_source)` has primary key `transaction_id`.
- `transactions.sender_id` and `transactions.receiver_id` are separate foreign keys to `accounts.account_id`. Each transaction has exactly one account in each role. An account can send zero or more transactions and receive zero or more transactions.

```mermaid
erDiagram
    ACCOUNTS ||..o{ TRANSACTIONS : sends
    ACCOUNTS ||..o{ TRANSACTIONS : receives
    ACCOUNTS {
        text account_id PK
    }
    TRANSACTIONS {
        text transaction_id PK
        integer step
        text transaction_type
        numeric amount
        text sender_id FK
        numeric sender_old_balance
        numeric sender_new_balance
        text receiver_id FK
        numeric receiver_old_balance
        numeric receiver_new_balance
        smallint is_fraud
        smallint is_flagged_fraud
        text data_source
    }
```

## Data dictionary and CSV mapping

`accounts.account_id` is a required `TEXT` identifier and the table's primary key. Its values come from the distinct union of the CSV's `nameOrig` and `nameDest` columns.

The transaction dictionary follows the CSV's column order.

| CSV column | PostgreSQL column | Type | Required for | Meaning |
| --- | --- | --- | --- | --- |
| `transaction_id` | `transaction_id` | `TEXT` | Both sources | Stable source transaction identifier and primary key |
| `step` | `step` | `INTEGER` | Both sources | Positive discrete time step |
| `type` | `transaction_type` | `TEXT` | Both sources | Transaction category |
| `amount` | `amount` | `NUMERIC` | Both sources | Finite, non-negative transaction amount |
| `nameOrig` | `sender_id` | `TEXT` | Both sources | Origin account and foreign key |
| `oldbalanceOrg` | `sender_old_balance` | `NUMERIC` | PaySim | Reported sender balance before the transaction |
| `newbalanceOrig` | `sender_new_balance` | `NUMERIC` | PaySim | Reported sender balance after the transaction |
| `nameDest` | `receiver_id` | `TEXT` | Both sources | Destination account and foreign key |
| `oldbalanceDest` | `receiver_old_balance` | `NUMERIC` | PaySim | Reported receiver balance before the transaction |
| `newbalanceDest` | `receiver_new_balance` | `NUMERIC` | PaySim | Reported receiver balance after the transaction |
| `isFraud` | `is_fraud` | `SMALLINT` | PaySim | Original fraud label, coded 0 or 1 |
| `isFlaggedFraud` | `is_flagged_fraud` | `SMALLINT` | PaySim | Original flagged-fraud indicator, coded 0 or 1 |
| `data_source` | `data_source` | `TEXT` | Both sources | Record provenance, either `paysim` or `synthetic` |

`TEXT` preserves the supplied identifiers, including prefixes and leading zeros, and lets check constraints define the two categorical domains. `INTEGER` stores the discrete step. `SMALLINT` stores the two numeric label codes, with a check restricting the permitted values. Exact `NUMERIC` stores decimal monetary values without a declared precision or scale that could round or reject valid input decimals. PostgreSQL's own type limits still apply. [PostgreSQL 17 numeric types](https://www.postgresql.org/docs/17/datatype-numeric.html)

## Integrity constraints

- Primary keys enforce uniqueness and require a value. The two mandatory foreign keys require both endpoints to exist in `accounts`.
- `step > 0` enforces a positive time step. Amounts may be zero and must be finite. In PostgreSQL, values below numeric positive infinity exclude both positive infinity and `NaN`, which sorts above other numeric values. [PostgreSQL 17 numeric types](https://www.postgresql.org/docs/17/datatype-numeric.html)
- The valid transaction categories are `CASH_IN`, `CASH_OUT`, `DEBIT`, `PAYMENT`, and `TRANSFER`. The valid provenance values are `paysim` and `synthetic`.
- Each available fraud label must be 0 or 1. PaySim rows require all four balances and both labels. Synthetic rows require SQL `NULL` in all six fields. The provenance check uses explicit `IS NULL` and `IS NOT NULL` tests because a PostgreSQL check also passes when its expression evaluates to unknown. [PostgreSQL 17 constraints](https://www.postgresql.org/docs/17/ddl-constraints.html)
- The sender and receiver pair can occur on many transactions. The row identity is `transaction_id`. Self-transfers are representable.

## Indexes

| Index | Key | Intended use |
| --- | --- | --- |
| Primary-key indexes | `accounts(account_id)`, `transactions(transaction_id)` | PostgreSQL creates these unique B-tree indexes for identity lookups and key enforcement |
| `transactions_sender_id_idx` | `transactions(sender_id)` | Find outgoing transactions for forward joins, path expansion, and fan-out |
| `transactions_receiver_id_idx` | `transactions(receiver_id)` | Find incoming transactions for reverse traversal and receiver-side joins |

The two explicit indexes are non-unique. PostgreSQL creates the referenced primary-key index automatically, while indexing the referencing foreign-key columns is a separate choice. [PostgreSQL 17 constraints](https://www.postgresql.org/docs/17/ddl-constraints.html)

A non-unique `(sender_id, receiver_id)` B-tree could help frequent lookups of an exact directed pair or scans of a sender's recipients. The initial design defers it until query plans show a benefit. Its leading sender column would also support sender-only lookups, so it could replace the sender index if justified. A receiver-leading access path remains useful for incoming lookups. [PostgreSQL 17 multicolumn indexes](https://www.postgresql.org/docs/17/indexes-multicolumn.html)

## Functional dependencies and normalization

The model assumes each account identifier denotes one graph node and each transaction identifier denotes one recorded event. `accounts` has only the key column, so it has no nontrivial functional dependencies. In `transactions`, `transaction_id` determines every other column. No other candidate key is assumed. The same endpoint pair can recur at the same step. An endpoint identifier alone cannot determine a transaction balance because the recorded balance can vary from one event to another.

Provenance controls which attributes are populated. Across the full relation, it does not determine a single amount, transaction type, or observed fraud label. Identifier prefixes are a convention of this dataset, treated as opaque key text in this model. The assessment assumes no additional business rules that determine a non-key column from another non-key column.

| Normal form | Assessment under those dependencies |
| --- | --- |
| 1NF | Each column stores one scalar value or a permitted SQL null. Each transaction occupies one row, including when a pair of accounts repeats. |
| 2NF | Both relations have single-column candidate keys under the stated model, so there are no partial dependencies on a proper subset of a key. |
| 3NF | Every non-key transaction attribute depends on the event key. There is no assumed transitive dependency through a non-key attribute. The account relation has no non-key attributes. |
| BCNF | Under the stated dependencies, the only determinant of a nontrivial dependency in the transaction relation is a superkey, and the account relation has no nontrivial dependencies. Reassess this if future business rules establish additional determinants. |

## Assumptions and limitations

- The four balances are historical snapshots recorded with a transaction. They describe the two endpoints at that event and imply no current account balance or reconciliation rule.
- Step is a discrete ordering attribute. Events in the same step can have an unknown relative order. The schema does not impose the observed dataset's upper step limit.
- The future import must insert endpoint accounts before their transactions and convert the six intentional synthetic CSV blanks to SQL `NULL`. Decimal values are stored exactly, but CSV presentation details such as leading zeros in amounts are outside the relational model.
- Namespace isolation and expected graph pattern counts are verified by dataset preparation. The schema treats identifiers as opaque and enforces endpoint existence. Planted patterns are controlled test cases, and their fraud labels are unavailable.
- The table names are unqualified and resolve in the session's target schema. Apply `schema.sql` before `indexes.sql` once execution is approved.
