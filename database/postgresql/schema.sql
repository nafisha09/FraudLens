BEGIN;

CREATE TABLE accounts (
    account_id TEXT PRIMARY KEY
);

CREATE TABLE transactions (
    transaction_id TEXT PRIMARY KEY,
    step INTEGER NOT NULL,
    transaction_type TEXT NOT NULL,
    amount NUMERIC NOT NULL,
    sender_id TEXT NOT NULL REFERENCES accounts (account_id),
    sender_old_balance NUMERIC,
    sender_new_balance NUMERIC,
    receiver_id TEXT NOT NULL REFERENCES accounts (account_id),
    receiver_old_balance NUMERIC,
    receiver_new_balance NUMERIC,
    is_fraud SMALLINT,
    is_flagged_fraud SMALLINT,
    data_source TEXT NOT NULL,

    CONSTRAINT transactions_positive_step CHECK (step > 0),
    CONSTRAINT transactions_valid_amount CHECK (amount >= 0 AND amount < 'Infinity'::NUMERIC),
    CONSTRAINT transactions_valid_type CHECK (
        transaction_type IN ('CASH_IN', 'CASH_OUT', 'DEBIT', 'PAYMENT', 'TRANSFER')
    ),
    CONSTRAINT transactions_valid_source CHECK (data_source IN ('paysim', 'synthetic')),
    CONSTRAINT transactions_valid_fraud CHECK (is_fraud IN (0, 1)),
    CONSTRAINT transactions_valid_flagged_fraud CHECK (is_flagged_fraud IN (0, 1)),

    -- PaySim supplies all six attributes. The synthetic generator leaves them empty.
    CONSTRAINT transactions_attributes_by_source CHECK (
        (
            data_source = 'paysim'
            AND sender_old_balance IS NOT NULL
            AND sender_new_balance IS NOT NULL
            AND receiver_old_balance IS NOT NULL
            AND receiver_new_balance IS NOT NULL
            AND is_fraud IS NOT NULL
            AND is_flagged_fraud IS NOT NULL
        )
        OR (
            data_source = 'synthetic'
            AND sender_old_balance IS NULL
            AND sender_new_balance IS NULL
            AND receiver_old_balance IS NULL
            AND receiver_new_balance IS NULL
            AND is_fraud IS NULL
            AND is_flagged_fraud IS NULL
        )
    )
);

COMMIT;
