import unittest

from replicas import replicas


class Existing(unittest.TestCase):
    def test_positive(self):
        self.assertEqual(replicas({"spec": {"replicas": 3}}), 3)

    def test_omitted(self):
        self.assertEqual(replicas({"spec": {}}), 1)

    def test_invalid(self):
        for value in (None, False, True, "2", -1, 1.5):
            with self.assertRaises(ValueError, msg=repr(value)):
                replicas({"spec": {"replicas": value}})
