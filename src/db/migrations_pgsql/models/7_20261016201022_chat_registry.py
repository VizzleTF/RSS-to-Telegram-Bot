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
    return """
        CREATE TABLE IF NOT EXISTS "chat_link" (
    "created_at" TIMESTAMPTZ NOT NULL,
    "updated_at" TIMESTAMPTZ NOT NULL,
    "id" SERIAL NOT NULL PRIMARY KEY,
    "user_id" BIGINT NOT NULL,
    "chat_id" BIGINT NOT NULL,
    "title" VARCHAR(255) NOT NULL,
    "kind" SMALLINT NOT NULL,
    "status" SMALLINT NOT NULL,
    CONSTRAINT "uid_chat_link_user_id_9d7cc9" UNIQUE ("user_id", "chat_id")
);
CREATE INDEX IF NOT EXISTS "idx_chat_link_chat_id_b3c6b6" ON "chat_link" ("chat_id");
COMMENT ON COLUMN "chat_link"."created_at" IS 'The time this row was created';
COMMENT ON COLUMN "chat_link"."updated_at" IS 'The time this row was updated';
COMMENT ON TABLE "chat_link" IS 'ChatLink model.';
        CREATE TABLE IF NOT EXISTS "chat_topic" (
    "created_at" TIMESTAMPTZ NOT NULL,
    "updated_at" TIMESTAMPTZ NOT NULL,
    "id" SERIAL NOT NULL PRIMARY KEY,
    "chat_id" BIGINT NOT NULL,
    "topic_id" INT NOT NULL,
    "title" VARCHAR(128) NOT NULL,
    "state" SMALLINT NOT NULL,
    CONSTRAINT "uid_chat_topic_chat_id_56766d" UNIQUE ("chat_id", "topic_id")
);
COMMENT ON COLUMN "chat_topic"."created_at" IS 'The time this row was created';
COMMENT ON COLUMN "chat_topic"."updated_at" IS 'The time this row was updated';
COMMENT ON TABLE "chat_topic" IS 'ChatTopic model.';"""


async def downgrade(db: BaseDBAsyncClient) -> str:
    return """
        DROP TABLE IF EXISTS "chat_link";
        DROP TABLE IF EXISTS "chat_topic";"""


MODELS_STATE = (
    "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"
    "X6xvZKbGt/+z8NyzKC"
)
