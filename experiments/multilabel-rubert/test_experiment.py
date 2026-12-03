"""Unit fixtures are numeric tensors, not synthetic email messages."""

import unittest

import numpy as np
import torch
from experiment import counts, masked_loss, select


class ExperimentTests(unittest.TestCase):
    def test_unknown_labels_have_zero_gradient(self):
        x = torch.zeros((2, 3), requires_grad=True)
        mask = torch.tensor([[1.0, 1.0, 0.0], [0.0, 0.0, 1.0]])
        masked_loss(x, torch.ones_like(x), mask, torch.ones(3), torch.ones(3)).backward()
        self.assertTrue(torch.equal(x.grad[mask == 0], torch.zeros(3)))
        self.assertTrue(bool((x.grad[mask == 1] != 0).all()))

    def test_counts(self):
        m = counts([1, 1, 0, 0], [0.9, 0.1, 0.8, 0.2], 0.5)
        self.assertEqual([m[k] for k in ("TP", "FP", "FN", "TN")], [1, 1, 1, 1])
        self.assertEqual(m["f1"], 0.5)

    def test_unknown_targets_do_not_change_loss(self):
        x = torch.tensor([[0.2, 0.3, 0.4]])
        mask = torch.tensor([[1.0, 0.0, 1.0]])
        a = masked_loss(x, torch.tensor([[1.0, 0.0, 0.0]]), mask, torch.ones(3), torch.ones(3))
        b = masked_loss(x, torch.tensor([[1.0, 1.0, 0.0]]), mask, torch.ones(3), torch.ones(3))
        self.assertEqual(a.item(), b.item())

    def test_threshold_uses_requested_objective(self):
        y, s = [1, 1, 0, 0], np.array([0.9, 0.2, 0.3, 0.1])
        self.assertEqual(select(y, s, "f2"), 0.2)


if __name__ == "__main__":
    unittest.main()
