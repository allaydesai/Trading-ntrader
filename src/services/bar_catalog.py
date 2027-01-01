"""The Nautilus Parquet catalog, reading each file on its own (nautilus 1.231).

Nautilus 1.231 hands a bar type's whole directory to its query engine as one table,
which requires every file's metadata to agree. A bar file records its price
precision, and a series can hold two: overwriting part of a two-decimal series from
a CSV with one decimal writes such a file. Every read of that series then fails with
"Fail to merge schema due to conflicting metadata".

Nautilus still reads file by file, as it did up to 1.221, when it is given the
files. So this catalog looks them up first. Bars come back in time order either way.
"""

from typing import Any

from nautilus_trader.persistence.catalog import ParquetDataCatalog

__all__ = ["BarCatalog"]


class BarCatalog(ParquetDataCatalog):
    """A ``ParquetDataCatalog`` that can read a series of mixed price precision."""

    def backend_session(
        self,
        data_cls: type,
        identifiers: list[str] | None = None,
        start: Any = None,
        end: Any = None,
        where: str | None = None,
        session: Any = None,
        files: list[str] | None = None,
        optimize_file_loading: bool = False,
        **kwargs: Any,
    ) -> Any:
        """Register the matching files one by one; see the stock method for the arguments."""
        if files is None and not optimize_file_loading:
            files = self._query_files(data_cls, identifiers, start, end)
        return super().backend_session(
            data_cls=data_cls,
            identifiers=identifiers,
            start=start,
            end=end,
            where=where,
            session=session,
            files=files,
            optimize_file_loading=optimize_file_loading,
            **kwargs,
        )
