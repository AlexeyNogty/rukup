import unittest
from datetime import datetime
import rules as r


class RuleTests(unittest.TestCase):
    def test_kind(self):
        self.assertEqual(
            [r.call_kind(i) for i in [1, 2, 19, 20]],
            ["short", "help", "help", "lesson"],
        )

    def test_scales(self):
        self.assertEqual(
            [r.tutor_scale(i) for i in [1, 5, 45, 60]],
            [
                None,
                {"max": 5, "weight": 0.5},
                {"max": 7, "weight": 1},
                {"max": 10, "weight": 1.5},
            ],
        )

    def test_tutor_rating(self):
        self.assertEqual(
            r.tutor_rating(
                [{"score10": 8, "weight": 0.5}, {"score10": 10, "weight": 1}]
            ),
            9.3,
        )
        self.assertIsNone(r.tutor_rating([]))

    def test_price(self):
        self.assertEqual(
            [
                r.price_ceiling(a, b)
                for a, b in [
                    (None, 9),
                    (9, 2),
                    (2.9, 5),
                    (3, 5),
                    (5, 5),
                    (7, 5),
                    (9, 5),
                    (10, 5),
                ]
            ],
            [0, 0, 300, 500, 800, 1200, 2000, 2000],
        )

    def test_cost(self):
        self.assertEqual(r.lesson_cost(59, 600), (0, 0, 0))
        self.assertEqual(r.lesson_cost(90, 800), (1200, 24, 1176))

    def test_student_rating(self):
        values = [1] + [5] * 30
        self.assertEqual(r.student_rating(values, 30), 5)
        self.assertEqual(r.student_rating(values), 4.9)
        self.assertIsNone(r.student_rating([]))

    def test_grade(self):
        ts = lambda s: datetime.fromisoformat(s).timestamp() * 1000
        self.assertEqual(r.grade_now(10, ts("2026-11-11"), ts("2027-08-31")), 10)
        self.assertEqual(r.grade_now(10, ts("2026-11-11"), ts("2027-09-01T12:00")), 11)
        self.assertEqual(r.grade_now(10, ts("2026-11-11"), ts("2029-01-01")), 12)
        self.assertEqual(r.grade_label(12), "выпускник")

    def test_hands(self):
        hands = [{"id": i, "since": i} for i in range(80)]
        a, b = r.pick_hands(hands, 1), r.pick_hands(hands, 2)
        self.assertEqual(len(a), 30)
        self.assertEqual(a[:20], b[:20])
        self.assertNotEqual(a, b)

    def test_answer(self):
        for answer, given in [
            ("0,5", "1/2"),
            ("12", " 12,0 "),
            ("Москва|москва город", "МОСКВА"),
            ("-3", "−3"),
        ]:
            self.assertTrue(r.is_correct(answer, given))
        self.assertFalse(r.is_correct("12", "13"))
        self.assertFalse(r.is_correct("12", ""))

    def test_score(self):
        self.assertEqual(
            r.work_score(
                [{"a": "1", "pts": 1}, {"a": "2", "pts": 2}, {"a": "да", "pts": 2}],
                ["1", "3", "Да"],
            ),
            (3, [True, False, True]),
        )


if __name__ == "__main__":
    unittest.main()
