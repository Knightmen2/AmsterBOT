"""Offline regression checks: python -m unittest test_database."""
import tempfile
import shutil
import sqlite3
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import main as app
from aiogram.types import User


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.original = app.DB_PATH
        app.DB_PATH = Path(self.tmp.name) / 'bot.db'
        shutil.copyfile(Path(__file__).parent / 'data/bot.db', app.DB_PATH)
        with sqlite3.connect(app.DB_PATH) as db:
            db.execute("INSERT INTO premium_users VALUES (991122, 'legacy', '2099-01-01T00:00:00Z', 111)")
        db.close()
        await app.init_db()

    async def asyncTearDown(self):
        app.DB_PATH = self.original
        self.tmp.cleanup()

    async def test_owner_isolation_and_migration(self):
        await app.init_db()
        self.assertTrue(await app.is_premium_user(991122, 111))
        self.assertFalse(await app.is_premium_user(991122, 222))
        await app.set_premium_user(991122, 'shared', 222)
        self.assertEqual(len(await app.premium_users_list(222)), 1)
        await app.remove_premium_user(991122, 222)
        self.assertTrue(await app.is_premium_user(991122, 111))
        self.assertFalse(await app.is_premium_user(991122, 222))
        self.assertEqual(await app.count_users(), 10052)
        self.assertEqual(await app.count_files(), 259)

    async def test_delivery_owner_and_button(self):
        await app.remove_premium_user(991122, 111)
        await app.meta_set('support_username:111', 'owner_contact')
        row = dict(file_type='document', file_id='test', caption='', owner_id=111,
                   source_chat_id=None, source_message_id=None, is_premium=1)
        await app.set_premium_user(991122, 'shared', 222)
        bot = AsyncMock()
        gate = await app.deliver_or_gate(bot, 991122, 991122, 'test', row)
        self.assertIsNotNone(gate)
        bot.send_document.assert_not_awaited()
        await app.send_stored_content(bot, 991122, row)
        keyboard = bot.send_document.call_args.kwargs['reply_markup']
        self.assertEqual(keyboard.inline_keyboard[0][0].url, 'https://t.me/owner_contact')

    async def test_upsert_and_foreign_file(self):
        await app.touch_user(User(id=998877, is_bot=False, first_name='Test', username='before'))
        db = await app.db_conn()
        try:
            await db.execute("UPDATE users SET first_seen='2000-01-01T00:00:00Z' WHERE user_id=998877")
            await db.execute("INSERT INTO files(file_id,file_hash,owner_id) VALUES('test-file','test-hash',111)")
            await db.commit()
        finally:
            await db.close()
        await app.touch_user(User(id=998877, is_bot=False, first_name='Test', username='after'))
        self.assertIsNone(await app.toggle_premium_file('test-hash', 222))
        self.assertTrue(await app.toggle_premium_file('test-hash', 111))
        db = await app.db_conn()
        try:
            row = await (await db.execute('SELECT first_seen,username FROM users WHERE user_id=998877')).fetchone()
            self.assertEqual(tuple(row), ('2000-01-01T00:00:00Z', 'after'))
        finally:
            await db.close()


if __name__ == '__main__':
    unittest.main()
