from pathlib import Path

from yt_library import core


def migrated_connection(db_path: Path):
    core.migrate_database(db_path)
    return core.connect(db_path)


def counted_id_type() -> type[str]:
    """A per-test ID type to bound matching work without timing the machine."""
    class CountedId(str):
        __hash__ = str.__hash__
        comparisons = 0

        def __eq__(self, other: object) -> bool:
            CountedId.comparisons += 1
            return super().__eq__(other)

    return CountedId
