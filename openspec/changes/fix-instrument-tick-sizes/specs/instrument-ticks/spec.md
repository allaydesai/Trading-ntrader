## ADDED Requirements

### Requirement: Equity price increment is the one-cent market tick
`build_equity` SHALL give a US equity or ETF built from bars a `price_increment` of 0.01 at
the bars' price precision, and SHALL keep `price_precision` equal to the bars' precision. It
SHALL refuse bars with fewer than two price decimals.

#### Scenario: IWM daily bars at 3 decimals
- **WHEN** an `IWM.ARCA` equity is built from daily bars priced `198.123`
- **THEN** its price precision is 3 and its price increment is `0.010`

#### Scenario: QQQ 1-minute bars at 4 decimals
- **WHEN** a `QQQ.NASDAQ` equity is built from 1-minute bars priced `402.1234`
- **THEN** its price precision is 4 and its price increment is `0.0100`, and the bars load
  and fill in a backtest

#### Scenario: bars too coarse for a cent
- **WHEN** an equity is built from bars priced `187.1`
- **THEN** a `ValueError` names the 0.01 tick

### Requirement: Futures price increment is the exchange tick
`build_futures_contract` SHALL set `price_increment` to the root's `tick_size` from the
contract specs at the instrument's price precision, and SHALL refuse a precision with fewer
decimals than the tick. An unknown root SHALL raise `FuturesSpecError`.

#### Scenario: ES and NQ
- **WHEN** the ES or NQ continuous contract is built at 2 decimals
- **THEN** its price increment is `0.25`

#### Scenario: precision too coarse
- **WHEN** ES is built at price precision 1
- **THEN** a `ValueError` names ES and the 0.25 tick

#### Scenario: unknown root
- **WHEN** a FUTURES catalog row for root `XX` is loaded
- **THEN** `FuturesSpecError` reports an unknown futures root
