import unittest

from tools.review import cases, review


class ReviewTests(unittest.TestCase):
    def test_examples(self):
        for name, case in cases().items():
            with self.subTest(name=name):
                self.assertEqual(review(case, case["reference"]), ([], []))
                self.assertTrue(review(case, "")[0])

    def test_revision(self):
        missing, unexpected = review(cases()["correction"], "周五先给 5％ 的新用户开")
        self.assertIn("5%", unexpected)
        self.assertIn("10% / 百分之十", missing)

    def test_number_boundary(self):
        missing, unexpected = review(cases()["correction"], "110% 或 15%")
        self.assertIn("10% / 百分之十", missing)
        self.assertEqual(unexpected, [])
