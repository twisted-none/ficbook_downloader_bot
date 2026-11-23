class Subscriptions:
    def __init__(self, connect):
        self.connect = connect

    @staticmethod
    def initialize(db):
        db.execute("""CREATE TABLE IF NOT EXISTS bot_subscription_grants (
            user_id BIGINT PRIMARY KEY, expires_at TIMESTAMPTZ)""")
        db.execute("""CREATE TABLE IF NOT EXISTS bot_subscription_payments (
            charge_id TEXT PRIMARY KEY, user_id BIGINT NOT NULL,
            expires_at TIMESTAMPTZ, refunded BOOLEAN NOT NULL DEFAULT FALSE,
            is_first BOOLEAN NOT NULL DEFAULT FALSE)""")
        db.execute("""CREATE INDEX IF NOT EXISTS bot_subscription_payments_user_idx
            ON bot_subscription_payments (user_id, expires_at DESC)""")
        db.execute("""CREATE TABLE IF NOT EXISTS bot_subscription_checkout (
            user_id BIGINT PRIMARY KEY, expires_at TIMESTAMPTZ NOT NULL)""")

    def reserve_checkout(self, user_id):
        with self.connect() as db:
            return db.execute("""INSERT INTO bot_subscription_checkout (user_id, expires_at)
                SELECT %s, now() + interval '5 minutes'
                WHERE NOT EXISTS (SELECT 1 FROM bot_subscription_payments WHERE user_id = %s
                    AND NOT refunded AND expires_at > now())
                ON CONFLICT (user_id) DO UPDATE SET expires_at = EXCLUDED.expires_at
                WHERE bot_subscription_checkout.expires_at <= now()
                RETURNING user_id""", (user_id, user_id)).fetchone() is not None

    def active(self, user_id):
        with self.connect() as db:
            return db.execute("""SELECT
                EXISTS (SELECT 1 FROM bot_subscription_grants WHERE user_id = %s
                    AND (expires_at IS NULL OR expires_at > now()))
                OR EXISTS (SELECT 1 FROM bot_subscription_payments WHERE user_id = %s
                    AND NOT refunded AND expires_at > now()) AS active""", (user_id, user_id)).fetchone()['active']

    def paid_period(self, user_id):
        with self.connect() as db:
            return db.execute("""SELECT charge_id, expires_at FROM bot_subscription_payments
                WHERE user_id = %s AND NOT refunded AND expires_at > now()
                ORDER BY expires_at DESC LIMIT 1""", (user_id,)).fetchone()

    def access_periods(self, user_id):
        with self.connect() as db:
            return db.execute("""SELECT
                (SELECT max(expires_at) FROM bot_subscription_payments
                 WHERE user_id = %s AND NOT refunded AND expires_at > now()) AS paid_until,
                (SELECT expires_at FROM bot_subscription_grants
                 WHERE user_id = %s AND expires_at > now()) AS granted_until,
                EXISTS (SELECT 1 FROM bot_subscription_grants
                        WHERE user_id = %s AND expires_at IS NULL) AS permanent""",
                (user_id, user_id, user_id)).fetchone()

    def active_counts(self):
        with self.connect() as db:
            return self.read_active_counts(db)

    @staticmethod
    def read_active_counts(db):
        return db.execute("""WITH paid AS (
            SELECT DISTINCT user_id FROM bot_subscription_payments
            WHERE NOT refunded AND expires_at > now()
        ), granted AS (
            SELECT user_id FROM bot_subscription_grants
            WHERE expires_at IS NULL OR expires_at > now()
        )
        SELECT (SELECT count(*) FROM paid) AS paid,
               (SELECT count(*) FROM granted) AS granted,
               (SELECT count(*) FROM (
                   SELECT user_id FROM paid UNION SELECT user_id FROM granted
               ) AS active_users) AS total""").fetchone()

    def first_charge(self, user_id):
        with self.connect() as db:
            return db.execute("""SELECT charge_id FROM bot_subscription_payments
                WHERE user_id = %s AND is_first AND NOT refunded
                ORDER BY expires_at DESC LIMIT 1""", (user_id,)).fetchone()

    def grant(self, user_id, days):
        with self.connect() as db:
            db.execute("""INSERT INTO bot_subscription_grants (user_id, expires_at)
                VALUES (%s, now() + %s::integer * interval '1 day')
                ON CONFLICT (user_id) DO UPDATE SET expires_at = EXCLUDED.expires_at""", (user_id, days))

    def revoke(self, user_id):
        with self.connect() as db:
            db.execute('DELETE FROM bot_subscription_grants WHERE user_id = %s', (user_id,))

    def payment(self, charge_id, user_id, expires_at, is_first):
        with self.connect() as db:
            return db.execute("""INSERT INTO bot_subscription_payments
                (charge_id, user_id, expires_at, is_first) VALUES (%s, %s, %s, %s)
                ON CONFLICT (charge_id) DO NOTHING RETURNING charge_id""",
                (charge_id, user_id, expires_at, is_first)).fetchone() is not None

    def refund(self, charge_id, user_id):
        with self.connect() as db:
            db.execute("""INSERT INTO bot_subscription_payments (charge_id, user_id, refunded)
                VALUES (%s, %s, TRUE) ON CONFLICT (charge_id) DO UPDATE SET refunded = TRUE
                WHERE bot_subscription_payments.user_id = EXCLUDED.user_id""", (charge_id, user_id))
