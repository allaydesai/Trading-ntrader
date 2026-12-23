## ADDED Requirements

### Requirement: The stock/ETF import streams a file in chunks
The stock/ETF importer SHALL read a FirstRate file in fixed-size chunks and write one Parquet
part per chunk, so that its memory use depends on the chunk size and not on the file size. It
SHALL NOT read a written series back in full to verify it: it SHALL compare the row count
recorded in the Parquet footers with the number of bars written and SHALL read back a sample of
bars by timestamp.

#### Scenario: a 1-minute series
- **WHEN** a 1-minute file of N rows is imported with chunk size C
- **THEN** the series is stored as about N / C Parquet parts, reads back identical to a
  whole-file parse, and the metadata row records N bars only after the check passes

### Requirement: Streaming does not change the bars
The streamed parser SHALL produce the same bars as a whole-file parse of the same file:
close-stamped, sorted by stamp, with every price of the file at one precision equal to the
widest decimal count any price in the file carries (capped at 9, padded or rounded half-even
without floating point), and with a repeated stamp resolved to its last occurrence wherever the
repeat sits in the file, including in a later chunk.

#### Scenario: mixed decimals in the last chunk
- **WHEN** the only 3-decimal price of a file is in its last chunk
- **THEN** every bar of the file is emitted at precision 3

#### Scenario: a correction repeated at the end of the file
- **WHEN** the file's final day appears twice, the second copy with different values
- **THEN** the series holds one bar per stamp with the second copy's values, whether or not the
  two copies fall in the same chunk

### Requirement: A source with no bars keeps the existing series
An empty, bar-less or undecodable source SHALL fail with `No bars parsed from file` (or the
decode error) before anything on disk changes.

#### Scenario: empty re-import
- **WHEN** a series is already imported and its source file is now empty
- **THEN** the result is `failed` and the existing Parquet parts are untouched

### Requirement: An interrupted rewrite is re-imported
A rewrite SHALL leave `.import-incomplete` in the bar type's directory from before the old parts
are deleted until the new series is verified and recorded. A run that finds the marker SHALL
re-import the series even when the metadata row and the source agree.

#### Scenario: crash between the delete and the last part
- **WHEN** a rewrite dies after writing some parts
- **THEN** the marker remains, the metadata row is unchanged, and the next run reports
  `reimported` and ends with a complete series and no marker

### Requirement: Validation totals span the whole file
The OHLC/integrity flags of a streamed file SHALL be totalled over every chunk: the invalid-row
count in the log is the file's true count, and `ImportResult.warnings` lists the first flagged
rows, numbered by their row in the file.

#### Scenario: invalid rows in different chunks
- **WHEN** four rows with `high < low` fall in three chunks
- **THEN** the import succeeds, `warnings` flags them, and `ohlc_sanity_flagged` logs 4 rows
