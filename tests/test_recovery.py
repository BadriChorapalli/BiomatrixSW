import struct
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from app.core import api_client as api, database as db, morx_device as morx, sync


def punch(day, code="1", clock="08:00:00"):
    return dict(date=str(day), user_id=code, name="", time=clock, status="CHECK IN")


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for obj, attr, value in [(db, "DB_PATH", str(Path(tmp.name) / "test.db")),
                                 (sync, "EXPORT_DIR", tmp.name)]:
            self.enterContext(patch.object(obj, attr, value))
        db.init_db()
        self.device = dict(id=1, name="Test", ip="localhost", port=1, password=0, brand="Morx")
        self.end = date.today()
        self.start = self.end - timedelta(days=3)
        self.pull = self.enterContext(patch.object(sync, "pull_attendance"))
        self.send = self.enterContext(patch.object(api, "bulk_mark_by_biocodes"))
        self.enterContext(patch.object(db, "get_all_code_mappings", return_value={"1": {"si_user_id": 42}}))

    def test_one_read_gap_empty_day_late_checkout_and_repeat(self):
        db.set_setting("daily_sync_1", str(self.start))
        db.save_marked_today("1", str(self.start), f"{self.start}T16:00:00+05:30")
        self.pull.return_value = True, [punch(self.start), punch(self.start, clock="19:00:00"),
                                        punch(self.end - timedelta(days=1)), punch(self.end)]
        self.send.return_value = True, {"updated": 1}
        self.assertTrue(sync.sync_device(self.device)[0])
        self.assertEqual(self.pull.call_args.kwargs["start_date"], self.start)
        self.pull.assert_called_once()
        self.assertEqual(self.send.call_count, 3)
        self.assertIn("19:00", self.send.call_args_list[0].args[0][0]["check_out"])
        self.assertEqual(db.get_setting("daily_sync_1"), str(self.end))
        self.assertEqual(len(db.get_logs()), 4)
        sync.sync_device(self.device)
        self.assertEqual(self.send.call_count, 3)

    def test_failed_first_read_anchors_start_and_explicit_date_does_not_move_it(self):
        self.pull.return_value = False, "offline"
        self.assertFalse(sync.sync_device(self.device)[0])
        self.assertEqual(db.get_setting("daily_sync_1"), str(self.end))
        self.pull.return_value = True, []
        sync.sync_device(self.device, self.start)
        self.assertEqual(self.pull.call_args.kwargs["start_date"], self.start)
        self.assertEqual(db.get_setting("daily_sync_1"), str(self.end))

    def test_upgrade_uses_device_specific_success_only(self):
        with db.get_conn() as conn:
            for device, status, day in [(1, "SUCCESS", self.start), (1, "FAILED", self.end),
                                        (2, "SUCCESS", self.end)]:
                conn.execute("INSERT INTO sync_logs(device_id, status, message, synced_at) VALUES (?,?,?,?)",
                             (device, status, "done", f"{day} 10:00:00"))
        self.pull.return_value = True, []
        sync.sync_device(self.device)
        self.assertEqual(self.pull.call_args.kwargs["start_date"], self.start)

    def test_partial_failure_does_not_jump_over_gap(self):
        db.set_setting("daily_sync_1", str(self.start))
        self.pull.return_value = True, [punch(self.start), punch(self.end)]
        self.send.side_effect = [(False, "offline"), (True, {"created": 1})]
        self.assertFalse(sync.sync_device(self.device)[0])
        self.assertEqual(db.get_setting("daily_sync_1"), str(self.start))
        self.assertEqual(db.get_marked_today(str(self.start)), {})

    def test_complete_sorted_numbers_in_log_and_screen(self):
        self.pull.return_value = True, [punch(self.end, str(n)) for n in range(13, 1, -1)]
        screen = []
        sync.sync_device(self.device, log_callback=screen.append)
        for msg in (screen[-1], db.get_logs()[0]["message"]):
            self.assertIn("12 unmapped: 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13", msg)
        self.send.assert_not_called()

    def test_server_skips_are_not_recorded_as_marks(self):
        for key in ("locked_codes", "protected_codes", "unmatched_codes", "inactive_codes"):
            self.send.return_value = True, {key: ["1"]}
            self.assertIn("1", api.upload_attendance([punch(self.end)], "Test")[1])
            self.assertEqual(db.get_marked_today(str(self.end)), {})
        self.send.return_value = True, {"skipped_inactive": 1}
        self.assertFalse(api.upload_attendance([punch(self.end)], "Test")[0])

    def test_fallback_never_marks_unmatched(self):
        db.save_attendance(1, "Test", [punch(self.end), punch(self.end, "2")])
        self.send.return_value = True, {"created": 1, "unmatched": 1, "unmatched_codes": ["2"]}
        api.run_fallback_sync(str(self.end))
        self.assertEqual(db.get_marked_today(str(self.end)), {"1": None})


def framed(data):
    result = b""
    for i in range(0, len(data), 1020):
        packet = morx._FRAME + data[i:i+1020]
        result += packet + struct.pack("<H", morx._cs16(packet))
    return result


class Decoder(unittest.TestCase):
    def test_enrollment_split_across_frames(self):
        data = framed(b"".join(struct.pack("<Ixxxx", i) for i in range(180)))
        self.assertEqual([r["user_id"] for r in morx._parse_user_stream(data)], list(range(180)))

    def test_log_checksum_and_missing_packet(self):
        data = framed(struct.pack("<IIBxxx", 800000000, 13, 1) * 90)
        self.assertEqual(len(morx._decode_logs(data, 90)), 90)
        for bad in (data[:-1], data[:1026]):
            with self.assertRaises(ValueError):
                morx._decode_logs(bad, 90)
