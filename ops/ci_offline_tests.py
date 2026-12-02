"""Run one module group from the offline unittest suite."""

import argparse
from types import ModuleType
import unittest


# CI run 46824795056 measured about 55, 56, and 56 seconds in these
# three groups. New modules go in group 3 until the next rebalance.
MODULE_SHARDS = {
    "test_reader_selection": 1,
    "test_external_origin": 1,
    "test_telegram_pull": 2,
    "test_byparr_session": 2,
    "test_versioned": 2,
    "test_library_author_title": 2,
}


class ShardLoader(unittest.TestLoader):
    def __init__(self, shard: int) -> None:
        super().__init__()
        self.shard = shard

    def loadTestsFromModule(self, module: ModuleType, *, pattern: str | None = None) -> unittest.TestSuite:
        if MODULE_SHARDS.get(module.__name__, 3) != self.shard:
            return unittest.TestSuite()
        return super().loadTestsFromModule(module, pattern=pattern)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("shard", type=int, choices=(1, 2, 3))
    args = parser.parse_args()
    suite = ShardLoader(args.shard).discover("tests")
    if not suite.countTestCases():
        raise SystemExit(f"No tests found for shard {args.shard}")
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(not result.wasSuccessful())


if __name__ == "__main__":
    main()
