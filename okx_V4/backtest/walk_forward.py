"""Time-ordered walk-forward split utility with a label-horizon embargo."""
from numbers import Integral


def walk_forward_splits(n_rows, train_size, test_size, step_size=None, embargo=0):
    step_size = test_size if step_size is None else step_size
    values = (n_rows, train_size, test_size, step_size, embargo)
    if any(not isinstance(value, Integral) or isinstance(value, bool) for value in values):
        raise ValueError("split sizes, step_size, and embargo must be integers")
    if n_rows < 0 or train_size <= 0 or test_size <= 0 or step_size <= 0 or embargo < 0:
        raise ValueError("require n_rows >= 0, positive train/test/step sizes, and embargo >= 0")
    start = 0
    while start + train_size + embargo + test_size <= n_rows:
        train_end = start + train_size
        test_start = train_end + embargo
        test_end = test_start + test_size
        yield slice(start, train_end), slice(test_start, test_end)
        start += step_size
