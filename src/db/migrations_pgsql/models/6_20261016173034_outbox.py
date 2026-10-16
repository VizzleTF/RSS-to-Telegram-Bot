#  RSS to Telegram Bot
#  Copyright (C) 2026  RSStT contributors
#
#  This program is free software: you can redistribute it and/or modify
#  it under the terms of the GNU Affero General Public License as
#  published by the Free Software Foundation, either version 3 of the
#  License, or (at your option) any later version.
#
#  This program is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU Affero General Public License for more details.
#
#  You should have received a copy of the GNU Affero General Public License
#  along with this program.  If not, see <https://www.gnu.org/licenses/>.

from tortoise import BaseDBAsyncClient

RUN_IN_TRANSACTION = True


async def upgrade(db: BaseDBAsyncClient) -> str:
    # Subs that require a forum topic but have none got no posts at all, while the notifier ignores require_topic
    # now: deactivate them (visible in /list) instead of letting them post to General all of a sudden.
    return """
        UPDATE "sub" SET "state" = 0
    WHERE "require_topic" AND ("message_thread_id" IS NULL OR "message_thread_id" <= 1);
        CREATE TABLE IF NOT EXISTS "outbox" (
    "created_at" TIMESTAMPTZ NOT NULL,
    "updated_at" TIMESTAMPTZ NOT NULL,
    "id" SERIAL NOT NULL PRIMARY KEY,
    "entry" BYTEA NOT NULL,
    "attempts" SMALLINT NOT NULL,
    "next_try_at" TIMESTAMPTZ NOT NULL,
    "sub_id" INT NOT NULL REFERENCES "sub" ("id") ON DELETE CASCADE
);
COMMENT ON COLUMN "outbox"."created_at" IS 'The time this row was created';
COMMENT ON COLUMN "outbox"."updated_at" IS 'The time this row was updated';
COMMENT ON TABLE "outbox" IS 'Outbox model.';"""


async def downgrade(db: BaseDBAsyncClient) -> str:
    return """
        DROP TABLE IF EXISTS "outbox";"""


MODELS_STATE = (
    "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"
)
