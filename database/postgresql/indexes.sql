BEGIN;

-- Outgoing transaction lookups for directed joins and fan-out analysis.
CREATE INDEX transactions_sender_id_idx ON transactions USING btree (sender_id);

-- Incoming transaction lookups for reverse traversal and receiver-side joins.
CREATE INDEX transactions_receiver_id_idx ON transactions USING btree (receiver_id);

COMMIT;
