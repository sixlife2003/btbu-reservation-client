import importlib
import unittest


class EntryPointTests(unittest.TestCase):
    def test_final_import_has_main_without_prompting(self):
        module = importlib.import_module("final")
        self.assertTrue(callable(module.main))

    def test_gui_import_does_not_create_window(self):
        module = importlib.import_module("gui")
        self.assertTrue(callable(module.main))
        self.assertTrue(hasattr(module, "ReservationGUI"))

    def test_gui_form_values_build_a_request(self):
        module = importlib.import_module("gui")
        request = module.build_request_from_values(
            "user1",
            {
                "device_id": "101",
                "date": "2026-07-23",
                "begin_clock": "10:00:00",
                "end_clock": "20:00:00",
                "target_time": "2026-07-22 23:09:59",
                "advance_seconds": "1.5",
                "duration_seconds": "5",
                "mode": "standard",
            },
        )
        self.assertEqual(request.device_id, 101)
        self.assertEqual(request.begin_time, "2026-07-23 10:00:00")

    def test_gui_form_rejects_non_numeric_seat(self):
        module = importlib.import_module("gui")
        with self.assertRaisesRegex(ValueError, "座位号"):
            module.build_request_from_values(
                "user1",
                {
                    "device_id": "A-101",
                    "date": "2026-07-23",
                    "begin_clock": "10:00:00",
                    "end_clock": "20:00:00",
                    "target_time": "2026-07-22 23:09:59",
                    "advance_seconds": "1.5",
                    "duration_seconds": "5",
                    "mode": "standard",
                },
            )


if __name__ == "__main__":
    unittest.main()
