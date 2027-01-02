# MarketCap Ranking

미국 상장 종목의 시가총액과 본장 종가를 기록하는 GitHub Pages 사이트입니다. **보통주·ADR·ETF를 포함하고, 티커마다 독립된 순위를 계산합니다.** 알파벳 A(GOOGL)·C(GOOG), 버크셔 A·B도 별도 행과 별도 이력으로 표시합니다.

사이트: https://syuka-fan.github.io/MarketCapRanking/

순위 그래프는 상위 **10·20·30·40·50개**를 선택하거나 개별 종목을 최대 50개까지 비교할 수 있습니다. 종목 수에 맞춰 그래프 높이를 조절하고, 색상·선 모양과 종목 이름의 마우스/키보드 강조로 구분합니다. 긴 선택 목록과 거래일 상세 정보는 내부 스크롤로 확인합니다.

## 순위 산정

`티커별 시가총액 = 해당 티커 본장 가격 × 해당 티커 발행 주식수(ADR 수량 / ETF 좌수)`

- 가격은 Yahoo의 `regularMarketPrice`, 보통주·ADR의 발행수는 TradingView의 티커별 `total_shares_outstanding_current`를 우선 사용합니다. 누락되면 Yahoo의 `sharesOutstanding`으로 보완합니다. 회사 전체를 환산한 `marketCap`, `impliedSharesOutstanding`은 순위 산식에 사용하지 않습니다.
- ETF 좌수는 TradingView의 ETF 전용 `shares_outstanding` 일괄 응답을 우선 사용하고, 없는 종목은 Yahoo가 제공한 해당 ETF의 `sharesOutstanding`을 사용합니다. 펀드 전체 순자산인 `netAssets`로 대신 계산하지 않습니다.
- ADR의 발행수에 예탁 비율을 다시 곱하지 않습니다. USD로 거래되는 예탁증권 단위의 가격·수량으로 계산합니다.
- 금액은 Decimal로 계산해 USD 센트 단위로 저장합니다. 같은 금액은 `1, 2, 2, 4` 공동순위입니다. 화면 표시용 반올림은 순위에 영향을 주지 않습니다.
- 기업 식별자는 참고 메타데이터입니다. 순위·가격·그래프의 기본키는 개별 증권의 `instrument_id`이며 기업 단위로 합치거나 대표 티커를 고르지 않습니다.

한국투자증권 앱의 ‘실시간 랭킹 → 미국 시가총액’과 비교해 티커별 계산 방식을 검증했습니다. 가격 공급원은 Yahoo이며 한투 실시간 시세 API에 직접 연결하지 않습니다. 가격·발행수 갱신 시점과 확인 가능한 종목 범위가 달라 한투 화면과 매 순간 동일한 순위를 보장하지는 않습니다. 사이트는 수집 시각을 표시하는 정적 페이지입니다.

## 수집 범위와 검증

NYSE·Nasdaq·NYSE American·NYSE Arca·Cboe BZX의 USD 보통주, ADR, ETF가 대상입니다. 미국 상장 여부가 기준이며 기업 국적을 제한하지 않습니다. 테스트 종목·우선주·워런트·유닛·채권·ETN·권리는 제외합니다.

1. Yahoo 주식 및 ETF screener를 티커 순으로 **마지막 페이지까지** 읽습니다. 고정 티커 목록이나 상위 N개 저장 제한이 없습니다.
2. Nasdaq 공개 종목 명부의 거래소·ETF 표시·종목명과 대조합니다. 한국투자증권 공개 종목 마스터로 한국어 이름과 ADR 여부를 보완합니다. 마스터 파일은 시세나 시가총액 공급원이 아닙니다.
3. TradingView 주식·ADR·ETF screener의 전체 페이지에서 티커별 발행수와 ETF 상장좌수를 받아 가격과 연결합니다. 종목명부의 거래소·종목 유형, 공급자 심볼, 통화, 수집 시각을 확인하며, Arca ETF는 보관 원본의 TradingView 거래소 표기 `AMEX`와 대조합니다. 발행수의 출처와 수집 시각(`shares_captured_at`)을 기록합니다. 페이지 수집 시각이 없는 기존 Yahoo 원본은 해당 마감 묶음의 수집 시각을 사용합니다. 주식수·좌수는 수집 당시 공급자가 제공한 값이며 별도 공시 기준일이 제공되지 않을 수 있습니다.
4. 가격·수량·통화·거래 시각을 검증한 티커 전체를 순위에 포함합니다. 누락 티커와 사유는 `coverage`에 남기고, 화면에 보통주·ADR·ETF별 포함 수와 전체 제외 수를 표시합니다.

전체 가격 응답은 명부 대비 **98% 이상**을 확보해야 하며 중복/불완전 페이지는 거부합니다. 장중 순위는 유효 티커 98% 이상, 종가 순위는 해당 거래일의 종가·발행수가 확인된 티커 **90% 이상**(`minimum_closing_quote_coverage`), 최소 **1,000개**, 직전 기록 대비 **90% 이상**을 요구합니다. 미체결·미제공 종목은 날짜별로 제외하고, 포함 비율이 98% 미만이면 화면에 일부 종목만 확인된 순위임을 표시합니다. 무료 공개 데이터에서 확인 가능한 범위의 순위이며 누락 없는 공식 전 시장 순위는 아닙니다.

종가 순위를 저장하기 직전에 당일 명부·제외 사유·최종 순위 행을 확인하고 직전 확정 순위와 대조합니다. 계속 수집 대상인 이전 상위 100위 티커가 하나라도 빠지거나, 계속 대상인 기존 종목의 3% 이상이 빠지면 해당 후보의 확정을 보류합니다. 사이트에는 마지막 확정 순위와 보류 사유가 표시되고 Actions 요약에는 비교 기준일과 누락 상위 티커가 남습니다. 거래일별 보류 기록은 재시도 오류가 발생해도 유지하며, 해당 거래일의 확정 순위를 저장하면 해제합니다. 검증된 일봉은 배치마다 저장합니다. 중단 후 같은 거래일의 다음 예약 수집은 확인된 종가를 재사용하고 미확인 일봉을 이전 순위 순으로 다시 조회합니다. 배치에 종가가 없으면 잔여 요청 한도 안에서 해당 거래일의 Yahoo 일봉을 개별 조회합니다. 시도 횟수가 적은 티커부터 조회하고, 횟수가 같으면 직전 순위를 따릅니다. 최소 수집률과 순위 연속성 기준에 동시에 미달하면 순위를 보류하고 Actions 수집 단계를 실패로 기록합니다. 응답의 티커·통화·상품 유형·시간대·거래일을 검증하고 종가와 원본 응답을 저장합니다.

최근 마감일은 Yahoo Spark의 하루 범위로 조회합니다. 보류된 날의 거래일 불일치 종목은 다음 정규장 또는 다음 마감 수집 때 날짜가 명시된 일봉을 다시 대조합니다. 원래 명부와 상품 유형, 거래소, 티커가 일치하고 당시 시세와의 차이가 반 센트 이내인 경우에만 해당 일봉과 보류 당시 발행수를 사용합니다. 같은 마감 세션의 재시도에서는 명부와 상품 유형이 같고 기업 행동 기록이 없는 종목의 검증된 발행수를 재사용할 수 있습니다.

보통주·ADR의 발행수가 없으면 Yahoo 시세 API로 티커를 지정해 재조회합니다. 장중에는 명부와 발행수가 확인됐지만 목록에서 빠진 티커의 시세도 함께 조회합니다. 실행당 최대 3묶음(각 75개)이며 기존 요청 한도에 포함합니다. 원본 응답은 `quote_batches`에 저장하고 재처리 때도 거래소·상품 유형·통화·수집 세션을 검사합니다. 발행수 보완으로 기존 가격을 변경하지 않으며 장중 시세에는 기존 시점·수집률 검사를 그대로 적용합니다.

발행수 목록을 읽다가 공급자가 보고한 총 건수가 바뀌면 해당 목록(주식·ADR 또는 ETF)의 페이지를 모두 버리고 처음부터 다시 조회합니다. `max_retries`와 전체 요청 한도를 지키며, 총 건수가 유효하지 않거나 HTTP 429가 발생하면 재시도하지 않습니다.

실시간 수집에서 순위가 보류되면 `holds.json`의 `candidate_revision`이 `candidates/<거래일>/revisions/`의 원본 및 판정 기록을 가리킵니다. `--refresh`는 이 기록을 우선 사용합니다. 후속 일봉 원본은 `close-requests/<거래일>_<거래일>/follow-up/`에 저장합니다. 거래소 분할 응답이 요청 거래소와 다르면 해당 거래소를 다시 읽고 불일치 행을 `inspection/screener/`에 기록합니다.

`config/settings.json`은 자체 요청 제한을 분당 20회, 실행당 최대 180회로 설정합니다. 보통주·ADR·ETF 및 발행수 보완을 포함한 정상 수집은 확인 당시 약 77회였으며, 총 한도에는 목록 변동에 따른 재시도 여유를 포함합니다. Yahoo의 쿠키·인증과 보조 데이터 요청도 함께 셉니다. 429 응답에는 즉시 중단하며 빠른 재시도를 하지 않습니다. 조회 도중 주식/ETF 목록이 바뀌면 영향을 받은 screener만 최대 3회 다시 읽되 같은 요청 예산을 지킵니다. 페이지에서 티커가 중복되면 해당 목록을 버리고 첫 페이지부터 티커 내림차순으로 다시 읽습니다. 중복이 반복되면 요청당 200개로 페이지 경계를 바꿔 재수집합니다. 재시도 여유가 한 번만 남았거나 두 방식이 모두 실패하면 거래소별로 수집하고 거래소 일치 여부, 거래소 간 중복과 전체 건수를 검증합니다. 장중 Yahoo 총수의 1% 이내 변동은 마지막 페이지까지 읽은 후 최종 건수와 중복 여부를 검증합니다. 공급자가 보장하는 할당량이나 가용성은 아닙니다.

Yahoo 요청에서 타임아웃이나 일시적인 연결 끊김이 발생하면 동일한 요청을 최대 2회 추가 시도합니다(`network_retries`). 재시도 전 5초, 15초에 최대 1초의 무작위 지연을 더해 기다리며, 요청 제한 시간은 30초입니다. 실행 전체의 추가 시도는 최대 10회(`max_network_retries_per_run`)이며 실패한 시도도 분당·실행당 요청 예산에 포함합니다. 쿠키·인증 토큰·종목 목록·일봉 조회에 적용하고, 성공한 페이지는 유지합니다. HTTP 429, 인증서 오류, 인증·응답 구조·데이터 검증 오류는 이 네트워크 재시도 대상에서 제외합니다. yfinance 내부 네트워크 재시도는 꺼서 횟수가 중첩되지 않게 합니다. 기존 `max_retries`는 종목 목록 변동에 따른 전체 목록 재조회용입니다. 재시도·회복·최종 실패 로그에는 요청 경로, 예외 종류, 시도 횟수를 남기고 쿠키·인증 토큰은 포함하지 않습니다. 한도 내에서 복구되지 않으면 마지막 정상 데이터를 보존하고 실행 실패를 보고합니다. 이 정책은 Yahoo 요청에만 적용합니다.

## 종가와 장중 데이터

- 기본 실행은 **가장 최근에 마감된 미국 거래일 하루의 종가를 매번 다시 조회**합니다. 같은 값은 중복 저장하지 않습니다. 검증된 가격과 다른 응답은 기존 값을 유지하고 별도 기록합니다. 주말·휴장일·장중에는 직전 마감일을 대상으로 합니다. 과거 날짜 보충은 명시적으로 기간을 지정할 때만 실행합니다.
- 종가 수집은 현재 명부의 전체 보통주·ADR·ETF를 대상으로 합니다. 날짜가 확인되는 본장 가격을 우선 사용하고, 누락 종목은 Yahoo 일봉 API로 20개씩 조회합니다. 장중·시간외 값과 아직 마감되지 않은 날짜는 제외합니다. 현재 명부 기준이므로 과거에 상장폐지된 종목까지 복원하는 자료는 아닙니다.
- 본장 타임스탬프가 오래됐거나 마감 시각을 벗어나도 해당 거래일의 일봉 종가를 별도로 확인한 경우에는 그 가격을 사용합니다. 발행수는 같은 마감 후~다음 본장 시작 전 수집분만 연결하고, 가격과 발행수의 수집 근거를 마감 원본에 함께 보관합니다. 과거 2주 가격을 오늘 발행수와 연결하지 않습니다.
- `--allow-provisional`은 마지막 마감일 종가를 먼저 수집한 뒤 본장이 열린 동안 `provisional.json`도 갱신합니다. 화면과 CSV에 **장중·잠정**으로 표시하며 확정 거래일 수와 종가 그래프에 넣지 않습니다.
- 잠정 화면은 최근 14일 이내의 마지막 체결을 허용합니다. 당일 체결이 아니면 가격 옆과 CSV의 `quote_date`에 체결일을 표시합니다. 확정 종가는 해당 거래일의 가격만 허용합니다.
- 과거 종가는 시가총액·순위와 독립적으로 `closing-prices/`에 보관하고 사이트의 **전체 종목 종가 이력 CSV**로 제공합니다. 일봉 가격은 Yahoo의 주식분할 소급 조정이 적용될 수 있으며, 가격 기준은 각 행에 기록합니다. 미제공 날짜는 채워 넣지 않고 `close-status.json`에 날짜별 누락 종목을 기록합니다.
- 당시 발행주식수가 확인되는 마감 원본이 있는 경우만 과거 시가총액·순위로 저장합니다. 현재 발행수를 과거 종가에 곱해 순위를 만들지 않습니다. NYSE 달력으로 휴장일·서머타임·조기 폐장을 처리하고, 시총 원본이 없는 거래일은 `unrecoverable_dates`에 남깁니다. 재계산 대상이 아닌 공백은 양쪽에 같은 종목의 순위가 있으면 옅은 점선으로 연결합니다. 미확정일의 순위는 생성하지 않으며, 순위표가 있는 날 특정 종목만 빠졌다면 선을 끊습니다.

### 가격 근거 및 장중 연속성

- 다음 장의 전일 종가 필드는 `price-evidence/<날짜>/observations/`에 저장합니다. 이전 시세와 같은 값이 반복돼도 단독으로 종가를 확정하지 않습니다. `confirmed/`에 새로 승인한 행과 해시를 보존하고 `conflicts/`에 종가 또는 종목 식별 충돌을 기록합니다. 배포 전 검사가 기존 가격 변경과 증거 유실을 차단합니다.
- 공개 보류 중인 스냅샷도 종가 비교에 사용합니다. 소수점 이하 유효 자리가 네 자리 이내인 가격을 IEEE 754 단정밀도로 변환한 값과 정확히 일치하고 차이가 0.005달러 미만인 경우에만 표현 차이로 인정합니다. 기존 종가로 시가총액을 계산하고 원본 응답은 보존합니다. 적용 내역은 `precision_adjustments`와 Actions 요약에서 확인할 수 있습니다.
- 이전 거래일 일봉 요청 실패, 가격 충돌, 연속성 미달 등 격리 가능한 문제는 `deferred_recoveries`로 보고하고 최신 거래일 수집을 계속합니다. 증빙 손상이나 최종 무결성 검사 실패 시에는 저장과 배포를 중단합니다.
- 보류 날짜는 매 실행에서 확인합니다. 상위 종목 누락과 이전 시도 시각에 따라 날짜별로 재조회 예산을 나눕니다. `recovery/<날짜>.json`은 시도·미시도·복구·미복구·제외 건수와 마지막 검사 결과를 구분합니다. 일봉이 없는 날은 거래 정지나 거래 미발생으로 추정하지 않습니다.
- Yahoo가 ETF를 주식으로 표시하면 상장 명부, KIS 상품 분류, 같은 세션의 검증된 ETF 발행 좌수, Yahoo 거래소·통화·정식 명칭을 대조합니다. Yahoo 긴 이름 앞에 신탁명이 붙거나 긴 이름에서 `Index`가 생략된 경우에는 KIS의 시장 구분과 전체 영문명도 확인합니다. `Index` 생략 시에는 짧은 이름이 정식 명칭과 완전히 일치해야 합니다.
- 상장 명부가 NYSE American(`XASE`) 보통주로 분류한 펀드를 Yahoo가 `NYQ`로 반환하면 KIS의 `AMS` 시장 코드와 펀드 분류, 정식 종목명, 미국 동부 시간대, USD 통화, 같은 세션의 발행 수를 확인합니다. 명부의 보통주 표기와 Yahoo의 펀드 그룹명을 제외한 이름이 일치해야 하며, 중복된 KIS 시장 정보나 배당 이외의 기업 행동이 있으면 보정하지 않습니다.
- 위 보정은 시세 원본을 유지하며 `coverage.corroborated_etfs`와 `coverage.corroborated_exchanges`에 대상 티커를 기록합니다. 가격과 거래일은 기존 검증을 그대로 거칩니다.
- 장중 순위는 최근 확정 순위와 직전 장중 순위 양쪽을 대조합니다. 동일 세션의 검증값을 다시 사용한 행은 표에서 표시합니다. 마감 순위가 보류돼도 연속성 검사를 통과한 후속 장중 순위는 별도로 조회할 수 있습니다. 최초 기준을 충족하지 못하거나 상위 종목이 이탈하면 직전 정상 자료를 유지합니다.
- 독립 가격은 별도 사용권을 확보한 자료를 위한 `ArchivedPrices` 어댑터로 대조할 수 있습니다. 기본 수집은 해당 어댑터를 활성화하지 않습니다. 가격 근거가 충돌하면 자동 승격을 중단합니다.

### 2026년 12월 순위 재계산

12월 1·2·7·14·23·24·28·29일은 사이트를 내보낼 때 당일 종가에 직전 확정 거래일의 발행주식 수 또는 ETF 좌수를 곱합니다. 같은 날의 계산 가능 종목을 시가총액 순으로 정렬하고 같은 금액은 공동 순위로 표시합니다. 23~29일의 네 거래일은 모두 22일의 수량을 사용합니다. 종목 식별 정보가 충돌하거나 한쪽 자료가 없으면 제외합니다. 이후 분할, 증자, ETF 설정·환매에 따라 실제 순위와 다를 수 있습니다.

차트의 ◆, 날짜 선택, 순위표에 재계산 여부를 표시합니다. `index.json`의 `recalculated`는 재계산일과 수량 기준일의 대응표입니다. 각 날짜 파일과 차트 이력에도 `shares_as_of`를 기록합니다. 재계산일은 `closed_dates` 및 확정 원본에 넣지 않으며, 실제 확정본이 복구되면 자동으로 확정본을 사용합니다. 재계산일 직후의 순위 변동은 재계산 순위와 비교합니다.

### 과거 기록 감사 및 복구

`data` 브랜치를 별도 작업 디렉터리에 체크아웃한 상태에서 실행합니다. 첫 세 명령은 읽기 전용입니다.

```bash
python scripts/audit_history.py .marketcap-data/ticker-v2
python scripts/audit_session_gaps.py origin/data
python scripts/compare_revisions.py e978780 b024bd7 2026-12-22
python scripts/audit_price_revisions.py
python scripts/recover_historical_rankings.py .marketcap-data/ticker-v2 evidence 2026-12-15
python scripts/verify_integrity.py .marketcap-data/ticker-v2
```

`audit_session_gaps.py`는 체크아웃을 바꾸지 않고 로컬에 있는 data 브랜치의 이력을 읽습니다. 누락 거래일별로 저장 종가 수, 당시 명부 기준 미수집 건수와 과거 `close-requests` 종목 원본의 뉴욕 수집 시각을 표시합니다. 미수집 건수의 `null`은 집계가 없다는 뜻입니다. `review_required`만 마감 시간대에 해당하며 해당 커밋의 발행 수와 가격 근거는 별도로 검증해야 합니다. `intraday`와 `wrong_session`은 마감 순위 복구에 사용할 수 없습니다. GitHub Actions 아티팩트는 별도로 확인합니다.

복구 명령은 기본적으로 후보만 계산합니다. `evidence`에는 해당 거래일을 포함하는 Yahoo 일봉 원본 묶음(`tickers`, `payload`, `fetched_at`)을 넣습니다. 인접 확정 순위에서 종목 식별자가 일치하고 당시 발행수와 일봉 근거가 유효한 행만 검토합니다. 현금배당 공지가 있으면 배당 조정 전 일봉과 당시 가격이 정확히 같아야 합니다. 다른 기업 행동은 제외합니다. 기존 종가·발행수를 유지하고 앞뒤 연속성 기준을 통과한 경우에만 `--apply`로 새 리비전을 생성할 수 있습니다. 적용 후 무결성 검사를 통과한 작업본만 배포합니다.

`scripts/restore_held_prices.py`는 검증 근거 저장 도입 이전의 미확정 날짜에 한해 봉인한 마감 수집본을 복원합니다. `--apply`가 없으면 변경하지 않습니다. 복원 시 이전 파일을 리비전으로 보존합니다. 이 경우에만 무결성 검사에 `--allow-held-restore`를 지정해 원본 및 이전 파일을 함께 대조합니다. 예약 수집에서는 허용하지 않습니다.

전체 종목의 최근 2주 종가를 한 번 보충하는 예시입니다. 아래 기간에는 마감된 10개 거래일이 있습니다. 이후 날짜를 생략한 실행은 마지막 마감일 하루만 갱신합니다.

```bash
marketcap collect-closes --data-dir data/ticker-v2 --from 2026-09-17 --to 2026-09-30 --max-requests 800
marketcap collect --data-dir data/ticker-v2 --allow-provisional
marketcap export --data-dir data/ticker-v2
```

보충 수집이 중단되면 같은 기간에 `--resume`을 붙여 저장된 요청부터 이어갑니다. `--archive <bundle.json>`은 보충 수집의 종목 명부를 고정할 때만 사용합니다. 일상 실행에는 둘 다 사용하지 않습니다. 2주치 전체 수집은 분당 20회 속도를 유지하며 약 30분이 걸리고, 명시적인 `--max-requests 800`은 해당 실행의 총 요청 한도만 늘립니다.

## 로컬 실행

Python 3.12와 Node.js 22를 사용합니다. API 키·유료 구독은 필요하지 않으며 기존 `.env`는 읽거나 변경하지 않습니다.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.lock
python -m pip install --no-deps -e .

marketcap probe
marketcap collect --data-dir data/ticker-v2 --allow-provisional
marketcap export --data-dir data/ticker-v2
cd web
npm ci
npm run dev
```

`python download.py`는 `marketcap collect`와 같습니다. `probe`는 소수 quote로 연결만 확인합니다. 전체 범위 조사와 보관 원본 재검증은 다음 명령을 사용합니다.

```bash
marketcap inspect-universe --data-dir data/ticker-v2
marketcap inspect-universe --archive data/ticker-v2/inspection/universe.json
```

가상 기업 24개의 **26개 티커를 각각 순위로 계산한** 약 1년의 수집·내보내기 테스트 데이터도 제공합니다. 테스트 출력은 별도 경로에 보관하며, 웹에서 사용하는 `web/public/data`에는 실제 수집 데이터만 내보냅니다.

```bash
marketcap demo --data-dir demo-data/ticker-v2
marketcap export --data-dir demo-data/ticker-v2 --output demo-data/site
```

## 데이터 보관과 스키마

버전 2는 티커별 순위입니다. 기존 기업 단위 버전 1과 섞지 않도록 Actions는 `data` 브랜치의 **`ticker-v2/`** 아래에 저장합니다. 이전 원본은 그대로 보존하며 새 정책의 종가 이력으로 가져오지 않습니다. 로컬에서도 기존 데이터와 다른 디렉터리를 지정하세요.

```text
ticker-v2/
  status.json
  close-status.json
  closing-prices/YYYY-MM-DD.json
  closing-prices/revisions/<거래일>/<내용 SHA-256>.json
  close-requests/<시작일>_<종료일>/<배치 해시>.json
  provisional.json
  provisional-bundle.json
  coverage/YYYY-MM-DD.json
  bundles/YYYY-MM-DD.json
  pending/<거래일>/<정책 해시>/
  snapshots/YYYY-MM-DD/
    current.json
    revisions/<내용 SHA-256>/
      snapshot.json
      securities.json
      prices.csv
      rankings.csv
      raw.json.gz
      complete.json
```

가격 CSV의 앞 세 컬럼은 `company_name,ticker,close`입니다. 잠정 CSV는 `close` 대신 `price`를 쓰고 `is_final_close=False`를 기록합니다. 순위 CSV에는 티커·유형·시가총액·발행수·발행수 출처·순위·산식을 포함합니다. 웹에는 `latest-rankings.csv`, `latest-prices.csv`, 티커별 `instruments/*.json`을 내보냅니다.

완성된 파일을 작성한 뒤 포인터를 교체합니다. 같은 입력은 중복 저장하지 않고, 정정은 새 리비전으로 남깁니다. `--refresh`는 보관한 원본으로 재처리하며 오늘 데이터로 과거를 덮어쓰지 않습니다. 공급원이나 산정 정책이 바뀌면 기존 이력과 혼합을 거부합니다.

## 별도 과거 종가 다운로드

```bash
marketcap download-closes --tickers AAPL,MSFT,GOOG,GOOGL --start 2026-09-01 --end 2026-09-30
marketcap download-closes --tickers AAPL,MSFT,GOOG,GOOGL
```

`config/symbols.json` 목록은 이 보조 기능에만 사용하며 순위 수집 범위를 제한하지 않습니다. `data/us_daily/<ticker>.csv`에 저장하고 마지막 기록 7일 전부터 겹쳐 받아 가격 정정을 반영합니다. 진행 중인 미국 거래일과 시간외 가격은 제외합니다. Yahoo 과거 `Close`는 주식분할을 소급 반영할 수 있으며, 이 가격만으로 과거 시총을 복원하지 않습니다. 실패한 티커의 기존 CSV는 유지합니다.

구조 참고: [`syuka-fan/stock`](https://github.com/syuka-fan/stock), 버전 `568d4f8b86027d56e2b97f6a186f9b91f45fd029`. 출처와 MIT 라이선스는 `THIRD_PARTY_NOTICES`에 기록했습니다.

## Actions와 Pages

Pages Source를 **GitHub Actions**로 설정합니다. `main` 푸시는 검증을 통과한 저장본만 다시 배포합니다. 실시간 재수집과 data 브랜치 쓰기는 예약·수동 실행에서만 진행합니다. 수집 전에 공통 CI에서 Python 테스트, 데모 내보내기, 웹 빌드와 브라우저 테스트를 실행합니다. 데이터는 별도 `data` 브랜치에 보관합니다.

정기 수집은 **한국 시간 화~토 09:00, 09:20**입니다. 같은 요일 19:10에는 미국 전날 날짜가 최신 확정일이고 상태가 `ok` 또는 `unchanged`이면 건너뜁니다. 그 외에는 NYSE 달력으로 마지막 마감일을 다시 확인해 수집합니다. 두 번째 실행도 마지막 마감일 종가를 재조회하여 정정을 반영합니다. 공개 중인 같은 날짜의 확정 종목이 빠지거나 발행 수·상품 유형·거래소가 달라지면 보류 이력과 관계없이 기존 순위를 유지합니다. `preserved_refreshes`와 `inspection/share-conflicts/`에 사유와 비교 결과를 기록합니다. 직전 후보가 보류된 경우 검증을 통과한 온전한 재수집본이 확보돼야 해제됩니다. 이전 날짜는 다시 받지 않고 동일한 값은 중복 저장하지 않습니다. 수동 실행에서 `from_date`를 지정하면 과거 종가 보충에 필요한 실행당 요청 한도를 800회로 늘립니다. `resume_backfill`은 같은 기간의 중단된 보충 수집을 이어받습니다. GitHub 예약 실행은 지연되거나 누락될 수 있습니다.

```yaml
schedule:
  - cron: '0,20 9 * * 2-6'
    timezone: Asia/Seoul
  - cron: '10 19 * * 2-6'
    timezone: Asia/Seoul
```

매 배포마다 티커 중복·한 순위에 한 티커·가격×발행수 산식·정렬·공동순위·CSV 일치·잠정/종가 이력 분리를 검사합니다. 배포 후 공개 URL의 `publication_id`까지 대조합니다. 수집 실패 시 마지막 정상 데이터를 실패 상태와 함께 배포하고 workflow는 실패로 보고합니다. 정상 데이터가 전혀 없으면 빈 사이트로 덮어쓰지 않습니다.

### 발행 수 감사와 검토 표시

`python scripts/audit_rankings.py .marketcap-data/ticker-v2 /tmp/audit.json`으로 읽기 전용 보고서를 만듭니다. 출력 경로는 운영 폴더 밖에 둡니다. 워크플로는 매 실행마다 확정본의 리비전·산식·순위를 확인하고 감사 결과를 30일간 별도 아티팩트로 보관합니다. `config/reviewed_gaps.json`은 기존 미복구일을 구별하는 목록이며 해당 날짜의 경고도 계속 표시합니다.

- `snapshots`에서 날짜별 해시, 종목 수, 합산 시가총액 및 누락 사유를 확인합니다. `omissions`에는 날짜와 종목별 제외 코드가 있습니다.
- `events`에는 발행 수 또는 시가총액 10배 이상 변동, 종목 식별 정보 변경, 기업행위 검토가 포함됩니다. `counts`는 직전 확정본에 같은 종목 ID가 있는 경우에만 누적 집계합니다. `reappearances`는 중간에 빠졌다 돌아온 티커의 10배 이상 변동입니다. 두 집계 모두 종목 식별 충돌 여부를 별도로 확인해야 합니다.
- `sensitivity`는 해당 종목만 같은 번들의 Yahoo 발행 수로 대체했을 때의 가상 순위와 시가총액 차이입니다. 공급처 간 불일치의 영향도 분석에만 사용합니다. `pending_splits`는 분할 충돌 뒤 발행 수가 그대로인 관측입니다. `small_etfs`는 ETF 발행좌수가 1 이하인 기록입니다.
- `MARKETCAP_RANK_AUDIT=/tmp/audit.json marketcap export --data-dir .marketcap-data/ticker-v2`로 같은 리비전의 검토 사유를 화면에 표시합니다. 원본의 미확정 여부와 공급처 차이는 자동 정정의 근거가 되지 않습니다. 오래된 타임스탬프 누락 건은 원래 리비전 그대로 감사합니다.
- 신규 확정 시 1좌 이하 ETF는 최초 관측에서도 제외합니다. 100배 이상 변동은 공백이나 공급처 일치와 관계없이 유효한 분할 근거를 요구합니다. 분할 시 주가 역비율과 발행 수 비율이 모두 신고 비율의 절반 초과, 두 배 미만이며 무변동보다 신고 비율에 가까워야 합니다. 같은 날짜의 중복 분할은 검토 대상으로 남깁니다.

- `provider_comparisons`는 첫 관측을 포함해 동일 세션·거래소·통화·종목 유형을 확인한 두 공급처의 수량 차이가 2배 이상인 경우입니다. 변동률과 독립적으로 검사합니다. 화면에서 2배 이상과 10배 이상을 따로 조회할 수 있습니다. 1,000배 이상 전일 대비 수량 변동은 분할 여부와 무관하게 보류합니다.
- `price_reviews`에는 순위 계산 종가와 종가 이력이 다른 티커별 값이 순서대로 기록됩니다. 2026-12-08의 기존 차이 2,152건은 그대로 공개하고 두 값을 함께 표시합니다. 새 차이나 기존 차이의 변경은 재검토 전까지 배포를 중단합니다.

### 저장과 배포 검증

일반 수집은 원본을 보관하고 네트워크 없이 순위를 재계산합니다. CI는 별도 디렉터리에 기록한 수집 해시와 변경된 번들을 대조합니다. 정정과 과거 복원은 각각의 전용 증빙을 검사합니다. `config/confirmed_baseline.json`은 data 커밋 `f3029b3`의 56개 확정일에 대한 원본과 리비전 해시입니다. 운영 감사에서는 `--require-baseline`으로 날짜 누락도 검사합니다. 새 원본으로 갱신하면 종전 원본은 `bundles/revisions`에 남습니다.

CI는 감사 파일의 SHA-256을 내보내기 단계에 전달합니다. 로컬에서 별도 해시 없이 보고서를 지정하면 원본으로 감사를 다시 실행합니다. 빌드 후에는 내보낼 때 기록한 배포 ID로 인덱스를 확인하고 `manifest.json`의 전체 파일 목록·크기·해시와 일별 순위 및 종목별 이력을 대조합니다. 검증 전 기록한 Git 트리와 저장 직전 트리가 일치해야 data 브랜치에 반영됩니다. 코드 푸시는 data를 변경하지 않습니다. 배포 후에는 주요 파일과 매 실행마다 순환하는 일별·종목별 파일 최대 32개를 확인합니다.

### 발행 수 정정 및 롤백

정정은 별도 data 작업본에서 한 거래일의 한 종목씩 진행합니다. 검토자가 출처·공개 시각·실제 마감 기준과 기업행위를 대조해야 합니다. 해시는 검토한 입력의 동일성을 확인하며 공급처의 신원을 인증하지 않습니다. 원본 전체가 정정 증빙으로 보관되므로 공개 가능한 수집기 마감 번들 JSON만 입력합니다. 외부 공시의 예상 수량, 현재 수량, 보간값, 이전 세션 이월값은 적용할 수 없습니다.

정정 기록 JSON에는 다음 필드가 필요합니다.

- `day`, `base`는 거래일과 현행 리비전 SHA-256입니다.
- `ticker`, `instrument_id`, `issuer_id`, `security_type`, `exchange`, `previous_units`는 기존 증권과 순위의 값입니다.
- `units`, `provider`, `captured_at`은 대조할 원본의 발행 수, 공급처, 시간대 포함 수집 시각입니다. 공급처는 `Yahoo Finance` 또는 `TradingView`입니다.
- `basis`는 `exact_close`, `source_url`은 출처 HTTPS 주소, `document_sha256`은 원본 파일의 SHA-256입니다. `reason`, `reviewer`에 근거와 검토자를 기록합니다.

```bash
ROOT=.marketcap-data/ticker-v2
python scripts/correct_ranking.py "$ROOT" record.json --document universe.json
# 영향도를 검토한 후 출력된 approval 값을 APPROVED에 지정합니다.
python scripts/correct_ranking.py "$ROOT" record.json --document universe.json --apply "$APPROVED"
python scripts/verify_integrity.py "$ROOT" --approved-correction "$APPROVED"
```

적용 전에는 `--apply "$APPROVED"` 대신 `--deny rejected --actor "$REVIEWER" --reason "$REASON"` 또는 `--deny revoked --actor "$REVIEWER" --reason "$REASON"`으로 거절·철회를 기록합니다. 거절·철회 기록은 별도 커밋으로 보존합니다. 이미 적용한 정정은 롤백으로 처리합니다. 사용한 승인 해시는 롤백 뒤에도 재사용할 수 없습니다.

`corrections/<거래일>/pending.json`이 남아 있다면 포인터 변경 여부와 관계없이 같은 패킷과 승인 해시로 재실행합니다. 완료 후에는 `ledger`의 순서, 이전 결정의 해시, 대상 리비전을 검증합니다. 롤백은 `day`, 현재 리비전 `base`, 되돌릴 정정의 승인 해시 `rollback`을 담은 기록으로 위 명령에서 `--document universe.json`을 빼고 별도의 새 승인 해시로 진행합니다. 원본 정정과 롤백은 각각 별도 커밋으로 검증합니다. 일반 수집 경로는 정정 승인 권한이 없고 이 명령은 원격에 푸시하지 않습니다.

### 발행 수 변동과 저장 전 검사

- 새 마감 순위는 같은 종목의 직전 확정값과 비교합니다. 일반주 5%, ADR 10%, ETF 20% 이상 증감은 `coverage.share_changes`에 기록합니다. 연속 거래일에 10배 이상 증가하거나 1/10 이하로 감소하면 같은 세션의 Yahoo와 TradingView 일치 또는 유효한 분할 근거를 요구합니다. 거래일 공백이 있으면 10배 이상 100배 미만의 변동은 기업행위 충돌이 없는 한 진단에 사용합니다. 1,000배 이상 또는 1/1,000 이하는 두 공급처가 일치해도 제외합니다.
- 분할은 두 거래일 사이에 효력이 발생한 공지만 사용합니다. 발행 수 비율과 역가격 비율 모두 무변동 대비 공시 비율에 배수 기준으로 더 가까워야 합니다. 종가나 발행 수를 분할 비율로 추정하지 않습니다. 불일치한 종목은 신규 수집에서 제외한 뒤 기존 상위 종목·연속성 검사를 거치며, 전체 거래일 복구에서는 해당 날짜를 보류합니다.
- 저장 전에는 변경된 확정 순위의 종목 ID, 시세, 통화, 발행 수 출처와 거래 세션, 종가 × 발행 수의 센트 단위 반올림 결과, 공동 순위를 재검사합니다. 과거 수집 시각이 없는 행은 기존 리비전과 순위 외의 모든 필드가 동일할 때만 유지합니다.
- `python scripts/audit_legacy_identity.py .marketcap-data/ticker-v2`는 구형 종가를 당시 보관 명부와 앞뒤 확정 순위로 대조합니다. `closing_window`가 거짓이면 해당 명부는 진단 전용입니다. 복구 시에는 별도의 마감 원본과 앞뒤 종목 ID·거래소·상품 유형·종목명 일치가 필요합니다.

### 실패한 실행의 마감 원본과 전체 거래일 복구

날짜를 지정하지 않은 장 마감 수집은 순위를 계산하기 전에 종목 원본과 검증한 종가를 러너 임시 디렉터리에 기록합니다. 이후 무결성 검사가 실패해도 Actions의 `closing-실행ID-시도번호` 아티팩트로 90일간 보관하도록 요청합니다. 실제 기간은 저장소 정책의 영향을 받습니다. 장중 수집이나 과거 종가 보충에서는 생성하지 않습니다. 수집이 중단되어 `universe.json`만 남으면 진단용으로만 사용합니다. 원본 업로드 실패는 경고로 보고합니다.

무결성 검사를 통과하면 같은 입력을 data 브랜치의 `share-evidence/<거래일>/<매니페스트 SHA-256>/`에도 저장합니다. 마감 원본과 종가를 함께 봉인하고 기존 증빙의 수정·삭제를 차단합니다. 종가가 완성되지 않으면 종목 원본만 봉인합니다. 이 경로에는 수집기가 비밀정보를 제거한 신뢰 가능한 원본만 사용하세요. 외부 API 응답은 여기에 넣지 않습니다.

```bash
python scripts/recover_missing_sessions.py .marketcap-data/ticker-v2 --dry-run
python scripts/audit_historical_shares.py .marketcap-data/ticker-v2 --start 2026-12-01 --end 2026-12-31 AAPL GOOG GOOGL SPY
python scripts/audit_historical_shares.py .marketcap-data/ticker-v2 --provider sparcero --start 2026-12-01 --end 2026-12-31 IVV
```

`recover_missing_sessions.py`는 기본적으로 읽기 전용입니다. 예약·수동 실행에서는 `--apply`로 비어 있는 거래일에 완전한 마감 원본이 하나뿐이고 충돌이 없을 때 기존 검증을 거쳐 복구합니다. `missing_share_capture`는 독립 보관 원본 부재, `missing_prices`는 종가 묶음 미완성, `multiple_captures`와 `conflict`는 수동 검토 대상입니다. 보류 기록과 기존 번들은 덮어쓰지 않습니다. 기존 1일 복구 명령은 신뢰할 수 있는 원본을 직접 지정할 때 사용합니다.

`audit_historical_shares.py`는 지정한 티커별로 Yahoo 또는 [Sparcero](https://sparcero.com/documentation/etf-details/) 시계열을 조회합니다. 후자는 환경 변수 `SPARCERO_API_KEY`가 필요하며 종목별 API 사용량이 발생합니다. 추정일이나 계산된 ETF 좌수는 제외합니다. 결과는 일치, 불일치, 미제공, 중복값 충돌, 대조 대상 없음으로 구분합니다. 티커 기준 비교만으로 당시 공개 시점과 종목 동일성을 증명할 수 없어 이 값은 순위에 사용하지 않습니다.

`audit_history.py`의 `missing_sessions`는 최초·최종 확정 순위 사이에서 NYSE 휴장일을 제외한 공백입니다. 전체 거래일이 빠졌다면 해당 저장소의 신뢰할 수 있는 실행에서 받은 아티팩트를 별도 디렉터리에 풀고 격리된 data 브랜치 작업본에서 검사합니다. 파일 해시는 손상 여부를 검사하며 출처를 인증하지 않습니다.

```bash
python scripts/recover_session.py .marketcap-data/ticker-v2 "$ARTIFACT_DIR" "$TRADE_DATE"
# 후보를 검토한 뒤 같은 작업본에서 적용하고 검증합니다.
python scripts/recover_session.py .marketcap-data/ticker-v2 "$ARTIFACT_DIR" "$TRADE_DATE" --apply
python scripts/verify_integrity.py .marketcap-data/ticker-v2
```

기본 실행은 원본 작업본을 변경하지 않습니다. 적용 시 수집과 종가 잠금을 함께 획득합니다. 복구 원본과 매니페스트, 검증된 번들의 해시를 `recovery/<거래일>.pending.json`에 남기고 스냅샷 포인터를 마지막에 교체합니다. 중단 시 같은 입력으로 재실행하세요. 기록과 일치하는 중단 작업만 재개하며, 검증이 끝나지 않은 작업본은 배포하지 않습니다. 기존 순위나 보류 기록, 마감 번들이 있으면 전체 날짜 복구를 거부합니다. 당시 발행수와 종가, 기존 가격과의 일치 여부, 앞뒤 순위 연속성을 확인합니다. 적용 후에는 저장된 증빙으로 순위를 재계산해 검증합니다. 위 명령은 원격 브랜치에 푸시하지 않습니다.

아티팩트 도입 이전의 기록은 `--legacy`를 붙이고 두 번째 인수로 신뢰할 수 있는 과거 data 커밋의 `ticker-v2` 디렉터리를 지정합니다. 동일 커밋의 `close-status.json`, `close-requests` 원본과 `closing-prices`가 필요합니다. 날짜, 수집 시각, 명부, 가격 출처와 값이 맞는 항목만 사용하며 검증하지 못한 종목은 순위에서 제외합니다. 예를 들어 2026-12-03의 자료는 data 커밋 `1f777b7`에 있습니다.

Actions 요약에서 순위 상태와 종가 누락 원인, 확정일 지연과 거래일 공백을 따로 확인합니다. 연속 오류·보류 횟수는 무결성 검사를 통과해 저장된 예약 실행을 기준으로 집계합니다. 최신 종가의 개별 일봉 요청을 과거 보류 건보다 먼저 처리합니다. 일괄 응답의 상품 유형이나 거래소가 다르면 종목 명부와 시세 정보가 일치하고 발행수와 기업 행동 조건을 충족한 경우에 한해 개별 일봉을 조회합니다. 개별 응답도 동일한 검증을 통과해야 합니다.

## 개발 검증

```bash
ruff check src tests scripts download.py
ruff format --check src tests scripts download.py
pytest
marketcap demo --data-dir demo-data/ticker-v2
marketcap export --data-dir demo-data/ticker-v2 --output demo-data/site
python scripts/verify_site.py demo-data/site
cd web
npm ci
npm run build
npx playwright install chromium
npm test
```

CI는 티커별 계산·ADR/ETF 포함·발행수 누락·전체 페이지 조회·날짜·중복 실행·과거 원본 복구·실패 보존과 브라우저 검색·개별 티커 비교·모바일 화면을 검증합니다. 브라우저 테스트의 가상 데이터는 `web/tests/fixtures/market.ts`에서 요청 응답으로만 주입하며 실제 데이터 파일을 덮어쓰지 않습니다. 60개 가상 종목의 순위 교차·긴 이름·누락 이력으로 10~50개 비교, PC/모바일 너비, 상세 정보 스크롤, 단일 거래일을 확인하고 `web/test-results`에 화면 캡처를 남깁니다. 게시 workflow는 `is_demo: true`인 데이터를 거부합니다.

데이터 출처: [Yahoo/yfinance](https://github.com/ranaroussi/yfinance), [Nasdaq 공개 명부](https://www.nasdaqtrader.com/trader.aspx?id=symboldirdefs), [한투 종목 마스터 정의](https://github.com/koreainvestment/open-trading-api/blob/main/stocks_info/overseas_stock_code.py), [TradingView ETF 발행좌수 정의](https://www.tradingview.com/support/solutions/43000748391-shares-outstanding/). 공개 데이터 접근과 재배포에는 각 제공자의 이용 조건이 적용됩니다.
