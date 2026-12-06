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
        db.execute('ALTER TABLE bot_subscription_payments ADD COLUMN IF NOT EXISTS renewal_enabled BOOLEAN')
        db.execute('ALTER TABLE bot_subscription_checkout ADD COLUMN IF NOT EXISTS query_id TEXT')
        db.execute("""CREATE TABLE IF NOT EXISTS bot_subscription_invoices (
            user_id BIGINT PRIMARY KEY, claim TEXT NOT NULL, lease_until TIMESTAMPTZ NOT NULL, url TEXT)""")
        db.execute("""CREATE TABLE IF NOT EXISTS bot_subscription_reminders (
            user_id BIGINT NOT NULL, expires_at TIMESTAMPTZ NOT NULL, lease_until TIMESTAMPTZ,
            PRIMARY KEY (user_id, expires_at))""")
        db.execute("""CREATE TABLE IF NOT EXISTS bot_subscription_trials (
            user_id BIGINT PRIMARY KEY, starts_at TIMESTAMPTZ,
            duration INTERVAL NOT NULL DEFAULT interval '168 hours')""")

    @staticmethod
    def _lock_access(db, user_id):
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended('ficbook.subscription:' || %s::text, 0))",
                   (user_id,))

    def activate_trial(self, user_id):
        with self.connect() as db, db.transaction():
            self._lock_access(db, user_id)
            created = db.execute("""INSERT INTO bot_subscription_trials (user_id, starts_at)
                SELECT %s, now() WHERE NOT EXISTS (
                    SELECT 1 FROM bot_subscription_grants WHERE user_id = %s AND expires_at IS NULL)
                ON CONFLICT (user_id) DO NOTHING RETURNING user_id""", (user_id, user_id)).fetchone()
            if created:
                self._schedule_trial(db, user_id)
            return created is not None

    @staticmethod
    def _schedule_trial(db, user_id):
        # Keep the unused portion when another period covers days of the trial.
        # A NULL start banks the remaining time while a permanent grant is active.
        db.execute("""UPDATE bot_subscription_trials AS trial SET
                duration = trial.duration - GREATEST(now() - trial.starts_at, interval '0'),
                starts_at = CASE WHEN EXISTS (
                    SELECT 1 FROM bot_subscription_grants AS g
                    WHERE g.user_id = trial.user_id AND g.expires_at IS NULL
                ) THEN NULL ELSE GREATEST(now(),
                    (SELECT max(expires_at) FROM bot_subscription_payments AS p
                     WHERE p.user_id = trial.user_id AND NOT p.refunded),
                    (SELECT expires_at FROM bot_subscription_grants AS g WHERE g.user_id = trial.user_id)
                ) END
            WHERE trial.user_id = %s AND (trial.starts_at IS NULL OR trial.starts_at + trial.duration > now())""",
                   (user_id,))

    def claim_invoice(self, user_id, claim):
        with self.connect() as db:
            row = db.execute("""INSERT INTO bot_subscription_invoices (user_id, claim, lease_until)
                VALUES (%s, %s, now() + interval '2 minutes')
                ON CONFLICT (user_id) DO UPDATE SET claim = EXCLUDED.claim,
                    lease_until = EXCLUDED.lease_until
                WHERE bot_subscription_invoices.url IS NULL AND bot_subscription_invoices.lease_until <= now()
                RETURNING claim""", (user_id, claim)).fetchone()
            if row:
                return True, None
            row = db.execute('SELECT url FROM bot_subscription_invoices WHERE user_id = %s', (user_id,)).fetchone()
            return False, row['url'] if row else None

    def store_invoice(self, user_id, claim, url):
        with self.connect() as db:
            return db.execute("""UPDATE bot_subscription_invoices SET url = %s
                WHERE user_id = %s AND claim = %s AND url IS NULL""", (url, user_id, claim)).rowcount == 1

    def release_invoice(self, user_id, claim):
        with self.connect() as db:
            db.execute('DELETE FROM bot_subscription_invoices WHERE user_id = %s AND claim = %s AND url IS NULL',
                       (user_id, claim))

    def reserve_checkout(self, user_id, query_id):
        with self.connect() as db:
            return db.execute("""INSERT INTO bot_subscription_checkout (user_id, expires_at, query_id)
                SELECT %s, now() + interval '5 minutes', %s
                WHERE NOT EXISTS (SELECT 1 FROM bot_subscription_payments WHERE user_id = %s
                    AND NOT refunded AND expires_at > now())
                ON CONFLICT (user_id) DO UPDATE SET expires_at = EXCLUDED.expires_at, query_id = EXCLUDED.query_id
                WHERE bot_subscription_checkout.expires_at <= now() OR bot_subscription_checkout.query_id = EXCLUDED.query_id
                RETURNING user_id""", (user_id, query_id, user_id)).fetchone() is not None

    def active(self, user_id):
        with self.connect() as db:
            return db.execute("""SELECT
                EXISTS (SELECT 1 FROM bot_subscription_grants WHERE user_id = %s
                    AND (expires_at IS NULL OR expires_at > now()))
                OR EXISTS (SELECT 1 FROM bot_subscription_payments WHERE user_id = %s
                    AND NOT refunded AND expires_at > now())
                OR EXISTS (SELECT 1 FROM bot_subscription_trials WHERE user_id = %s
                    AND starts_at <= now() AND starts_at + duration > now()) AS active""",
                (user_id, user_id, user_id)).fetchone()['active']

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
                        WHERE user_id = %s AND expires_at IS NULL) AS permanent,
                (SELECT CASE WHEN NOT refunded THEN renewal_enabled END FROM bot_subscription_payments
                 WHERE user_id = %s AND is_first ORDER BY expires_at DESC LIMIT 1) AS renewal_enabled,
                trial.user_id IS NOT NULL AS trial_used, trial.starts_at AS trial_starts_at,
                trial.starts_at + trial.duration AS trial_until
                FROM (SELECT %s::bigint AS user_id) AS account
                LEFT JOIN bot_subscription_trials AS trial USING (user_id)""",
                (user_id, user_id, user_id, user_id, user_id)).fetchone()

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
        ), trials AS (
            SELECT user_id FROM bot_subscription_trials
            WHERE starts_at <= now() AND starts_at + duration > now()
        )
        SELECT (SELECT count(*) FROM paid) AS paid,
               (SELECT count(*) FROM granted) AS granted,
               (SELECT count(*) FROM trials) AS trial_active,
               (SELECT count(*) FROM bot_subscription_trials) AS trial_total,
               (SELECT count(*) FROM (
                   SELECT user_id FROM paid UNION SELECT user_id FROM granted
                   UNION SELECT user_id FROM trials
               ) AS active_users) AS total""").fetchone()

    def first_charge(self, user_id):
        with self.connect() as db:
            return db.execute("""SELECT initial.charge_id, initial.renewal_enabled FROM (
                SELECT charge_id, refunded, renewal_enabled FROM bot_subscription_payments WHERE user_id = %s AND is_first
                ORDER BY expires_at DESC LIMIT 1) initial
                WHERE NOT initial.refunded AND EXISTS (SELECT 1 FROM bot_subscription_payments
                    WHERE user_id = %s AND NOT refunded AND expires_at > now())""", (user_id, user_id)).fetchone()

    def set_renewal_disabled(self, charge_id, user_id):
        with self.connect() as db:
            db.execute('UPDATE bot_subscription_payments SET renewal_enabled = FALSE WHERE charge_id = %s AND user_id = %s',
                       (charge_id, user_id))

    def charge_statuses(self, charge_ids):
        with self.connect() as db:
            return {row['charge_id']: row for row in db.execute("""SELECT charge_id, user_id, refunded
                FROM bot_subscription_payments WHERE charge_id = ANY(%s)""", (list(charge_ids),))}

    def reminders_due(self, *, limit=100):
        with self.connect() as db, db.transaction():
            db.execute('DELETE FROM bot_subscription_reminders WHERE expires_at <= now()')
            return db.execute("""WITH periods AS (
                SELECT user_id, max(expires_at) AS paid_until, NULL::timestamptz AS granted_until
                FROM bot_subscription_payments WHERE NOT refunded AND expires_at > now() GROUP BY user_id
                UNION ALL
                SELECT user_id, NULL::timestamptz, expires_at FROM bot_subscription_grants WHERE expires_at > now()
                UNION ALL
                SELECT user_id, NULL::timestamptz, starts_at + duration FROM bot_subscription_trials
                WHERE starts_at + duration > now()
            ), access AS (
                SELECT user_id, max(paid_until) AS paid_until,
                       GREATEST(max(paid_until), max(granted_until)) AS expires_at
                FROM periods GROUP BY user_id
            )
            SELECT access.user_id, access.expires_at, access.paid_until,
                (SELECT CASE WHEN NOT refunded THEN renewal_enabled END FROM bot_subscription_payments
                 WHERE user_id = access.user_id AND is_first ORDER BY expires_at DESC LIMIT 1) AS renewal_enabled
            FROM access WHERE access.expires_at <= now() + interval '24 hours'
              AND NOT EXISTS (SELECT 1 FROM bot_subscription_grants AS g
                              WHERE g.user_id = access.user_id AND g.expires_at IS NULL)
              AND NOT EXISTS (SELECT 1 FROM bot_subscription_reminders AS r
                              WHERE r.user_id = access.user_id AND r.expires_at = access.expires_at
                                AND (r.lease_until IS NULL OR r.lease_until > now()))
            ORDER BY access.expires_at, access.user_id LIMIT %s""", (limit,)).fetchall()

    def claim_reminder(self, user_id, expires_at):
        with self.connect() as db:
            return db.execute("""INSERT INTO bot_subscription_reminders (user_id, expires_at, lease_until)
                VALUES (%s, %s, now() + interval '10 minutes')
                ON CONFLICT (user_id, expires_at) DO UPDATE SET lease_until = EXCLUDED.lease_until
                WHERE bot_subscription_reminders.lease_until <= now()""", (user_id, expires_at)).rowcount == 1

    def complete_reminder(self, user_id, expires_at):
        with self.connect() as db:
            db.execute('UPDATE bot_subscription_reminders SET lease_until = NULL WHERE user_id = %s AND expires_at = %s',
                       (user_id, expires_at))

    def release_reminder(self, user_id, expires_at):
        with self.connect() as db:
            db.execute('DELETE FROM bot_subscription_reminders WHERE user_id = %s AND expires_at = %s',
                       (user_id, expires_at))

    def grant(self, user_id, days):
        with self.connect() as db, db.transaction():
            self._lock_access(db, user_id)
            db.execute("""INSERT INTO bot_subscription_grants (user_id, expires_at)
                VALUES (%s, now() + %s::integer * interval '1 day')
                ON CONFLICT (user_id) DO UPDATE SET expires_at = EXCLUDED.expires_at""", (user_id, days))
            self._schedule_trial(db, user_id)

    def revoke(self, user_id):
        with self.connect() as db, db.transaction():
            self._lock_access(db, user_id)
            db.execute('DELETE FROM bot_subscription_grants WHERE user_id = %s', (user_id,))
            self._schedule_trial(db, user_id)

    def payment(self, charge_id, user_id, expires_at, is_first):
        with self.connect() as db, db.transaction():
            self._lock_access(db, user_id)
            created = db.execute("""INSERT INTO bot_subscription_payments
                (charge_id, user_id, expires_at, is_first, renewal_enabled) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (charge_id) DO NOTHING RETURNING charge_id""",
                (charge_id, user_id, expires_at, is_first, True if is_first else None)).fetchone() is not None
            if created:
                db.execute('DELETE FROM bot_subscription_invoices WHERE user_id = %s', (user_id,))
                self._schedule_trial(db, user_id)
            return created

    def refund(self, charge_id, user_id):
        with self.connect() as db, db.transaction():
            self._lock_access(db, user_id)
            changed = db.execute("""INSERT INTO bot_subscription_payments (charge_id, user_id, refunded)
                VALUES (%s, %s, TRUE) ON CONFLICT (charge_id) DO UPDATE SET refunded = TRUE
                WHERE bot_subscription_payments.user_id = EXCLUDED.user_id AND NOT bot_subscription_payments.refunded
                RETURNING charge_id""", (charge_id, user_id)).fetchone()
            if changed:
                self._schedule_trial(db, user_id)
