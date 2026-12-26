CREATE TABLE reach_out_subscriptions (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES accounts(user_id) ON DELETE CASCADE,
    plan_id TEXT NOT NULL,
    allowance INTEGER NOT NULL CHECK (allowance IN (50, 100)),
    checkout_expires INTEGER NOT NULL,
    authorized INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    closed INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX reach_out_open_subscription
    ON reach_out_subscriptions(user_id) WHERE closed = 0;

CREATE TABLE reach_out_paid_periods (
    subscription_id TEXT NOT NULL REFERENCES reach_out_subscriptions(id) ON DELETE CASCADE,
    starts INTEGER NOT NULL,
    ends INTEGER NOT NULL CHECK (ends > starts),
    payment_id TEXT NOT NULL UNIQUE,
    PRIMARY KEY (subscription_id, starts)
);

CREATE TABLE reach_out_company_credits (
    user_id INTEGER NOT NULL REFERENCES accounts(user_id) ON DELETE CASCADE,
    period TEXT NOT NULL,
    company_id INTEGER NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    PRIMARY KEY (user_id, period, company_id)
);

INSERT INTO reach_out_company_credits (user_id, period, company_id)
SELECT DISTINCT log.actor_id, substr(log.created_at, 1, 7), log.target_id
FROM admin_audit_log log
JOIN accounts account ON account.user_id = log.actor_id
JOIN companies company ON company.id = log.target_id
WHERE log.action = 'contact_search' AND log.target_type = 'company' AND log.detail = 'requested';
