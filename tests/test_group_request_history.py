import tempfile
import unittest
from pathlib import Path

from wechatauto.group_request_history import GroupRequestHistory


class GroupRequestHistoryTests(unittest.TestCase):
    def test_records_only_completed_group_outcomes_by_account_and_wxid(self):
        with tempfile.TemporaryDirectory() as folder:
            history = GroupRequestHistory(Path(folder) / "history.sqlite3")
            base = {"wxid": "executor", "targetType": "GROUP", "targetWxid": "member"}
            history.remember(dict(base, sendStatus=0, exceptionInfo="not-found"))
            self.assertEqual(history.completed("executor"), set())
            history.remember(dict(base, sendStatus=0, exceptionInfo="already-friend"))
            self.assertEqual(history.completed("executor"), {"member"})
            self.assertEqual(history.completed("other-account"), set())

    def test_records_success_even_when_backend_report_may_fail(self):
        with tempfile.TemporaryDirectory() as folder:
            history = GroupRequestHistory(Path(folder) / "history.sqlite3")
            history.remember({"wxid": "executor", "targetType": "GROUP",
                              "targetWxid": "member", "sendStatus": 1})
            self.assertEqual(history.completed("executor"), {"member"})


if __name__ == "__main__":
    unittest.main()
