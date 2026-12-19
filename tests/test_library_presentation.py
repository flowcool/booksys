import unittest

from library.presentation import operator_reason


class PresentationTests(unittest.TestCase):
    def test_operator_reason_explains_scheduling_without_changing_backing_reason(self):
        self.assertIn('Téléchargement', operator_reason('Transfer is not confirmed finished'))
