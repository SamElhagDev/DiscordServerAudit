"""Shared base case: each test runs against a fresh temporary SQLite file."""
import os
import tempfile
import unittest

import database
from database import connection


class TempDBTestCase(unittest.TestCase):
    """Point the connection layer at a throwaway database for the duration of each test."""

    def setUp(self):
        fd, self._db_path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        self._orig_db_path = connection.DB_PATH
        connection.DB_PATH = self._db_path
        database.close_db()
        database.init_db()

    def tearDown(self):
        database.close_db()
        connection.DB_PATH = self._orig_db_path
        for suffix in ("", "-wal", "-shm"):
            try:
                os.unlink(self._db_path + suffix)
            except OSError:
                pass

    def execute(self, sql, params=()):
        with database.get_conn() as conn:
            return conn.execute(sql, params).fetchall()


class AsyncTempDBTestCase(unittest.IsolatedAsyncioTestCase):
    """Async variant of TempDBTestCase (setUp runs on the test's thread, like the sync one)."""

    setUp = TempDBTestCase.setUp
    tearDown = TempDBTestCase.tearDown
    execute = TempDBTestCase.execute
