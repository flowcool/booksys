"""Run one module group from the offline unittest suite."""

import argparse
from types import ModuleType
import unittest


# Balanced from the module times of CI run 52852597547 (about 159 seconds per group).
# New modules go in group 3 until the next rebalance.
MODULE_SHARDS = {
    "test_reader_selection": 1,
    "test_external_origin": 1,
    "test_library_admission": 1,
    "test_library_bundles": 1,
    "test_retired_bundle_recovery": 1,
    "test_work_actor": 1,
    "test_library_copy_recovery": 1,
    "test_library_funnel": 1,
    "test_convert_schema_3": 1,
    "test_reading_publication": 2,
    "test_library_file_evidence": 2,
    "test_operator_names": 2,
    "test_byparr_session": 2,
    "test_library_cover_guard": 2,
    "test_identification_limit": 2,
    "test_actionable_logging": 2,
    "test_work_items": 2,
    "test_retirement": 2,
}

# These tests need a pinned image. The byparr-image and bdnex-image jobs run them.
# Any other skipped test fails the group: a missing setting must not hide a test.
IMAGE_TESTS = (
    "test_byparr_session.SessionApiTests.",
    "test_actionable_logging.ByparrOutcomeTests.",
    "test_bdnex_engine.EngineTests.",
)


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
    hidden = [(test.id(), reason) for test, reason in result.skipped if not test.id().startswith(IMAGE_TESTS)]
    for name, reason in hidden:
        print(f"Unexpected skip: {name}: {reason}")
    raise SystemExit(bool(hidden) or not result.wasSuccessful())


if __name__ == "__main__":
    main()
