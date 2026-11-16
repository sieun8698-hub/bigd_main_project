"""
하루 3회(장이 열리는 날 오전 10시/12시/2시) 실행되는 알림 스크립트.
관심종목(watchlist.csv)의 현재가를 네이버 API로 조회해 텔레그램 텍스트 메시지로 보내고,
Turso DB에 저장된 과거 종가와 오늘 분봉으로 추이 그래프를 종목별로 그려 sendPhoto로 전송한다.

이번 장에서는 collect_daily_close.py가 DB에 저장한 과거 종가를 읽어와
그래프의 왼쪽에 추가한다. 따라서 오늘 하루치뿐 아니라 최근 종가의 흐름도 확인할 수 있다.

send_price_notification()으로 알림 로직 전체를 함수 하나에 감싸 두었다.
`python notify_stock_price.py`로 직접 실행하면 그 함수가 그대로 실행된다.
"""

import html

from stock_utils import (
    read_watchlist,
    load_price_history,
    fetch_naver_current_price,
    fetch_naver_intraday_minutes,
    send_telegram_message,
    send_telegram_photo,
    describe_price_trend,
    format_rate_badge,
    resolve_today_price,
    dedupe_daily_closes,
    build_price_chart,
)


def send_price_notification() -> bool:
    """관심종목 현재가 텍스트 메시지와 종목별 추이 그래프를 텔레그램으로 전송합니다.

    관심종목을 하나라도 처리했으면 True, 아무것도 하지 못했으면 False를 반환합니다.
    여기서 "아무것도 하지 못했다"에는 조회에 전부 실패한 경우뿐 아니라 조회는 됐는데
    텔레그램 전송이 전부 실패한 경우도 포함됩니다.
    """

    watchlist_codes = read_watchlist()
    if watchlist_codes is None:
        return False

    # 1. 네이버 API로 현재가 조회 후 텔레그램 텍스트 메시지 전송
    print("🚀 관심종목 현재가 조회 시작...")

    current_prices = {}  # code -> fetch_naver_current_price() 결과

    # 종목별 상세 정보(가격·등락 등)는 사진 캡션에 담기므로,
    # 헤더 문구만 먼저 만들어둔다.
    telegram_message = "📊 <b>내 관심종목 현재가</b>"

    for code in watchlist_codes:
        info = fetch_naver_current_price(code)

        if info is None:
            # 이 종목만 조회 실패해도 프로그램을 멈추지 않고 다음 종목으로 넘어간다.
            continue

        current_prices[code] = info

    if not current_prices:
        print("❌ 관심종목의 현재가를 하나도 가져오지 못했습니다. 네이버 API 상태를 확인해 주세요.")
        return False

    # 2. Turso DB에서 과거 종가 불러오기
    # load_price_history()는 DB에 저장된 종가를 읽어와 딕셔너리로 반환한다.
    # 예: {"005930": [{"date": "20261113", "close": 100000}]}
    price_history = load_price_history()

    # 3. 오늘 분봉 조회
    # 종목별 오늘 분봉을 미리 한 번씩만 조회해 딕셔너리에 담아둔다.
    # 헤더 문구와 그래프 루프에서 같은 종목의 분봉을 각각 조회하지 않도록 한다.
    intraday_by_code = {
        code: fetch_naver_intraday_minutes(code)
        for code in current_prices
    }

    # 추이 설명(describe_price_trend())은 종목마다 거의 같은 문구가 반복되므로,
    # 대표로 첫 종목의 데이터만 사용해 헤더 문구 아래 한 번만 붙인다.
    # next(iter(current_prices)): 딕셔너리에서 첫 번째 종목 코드를 꺼낸다.
    first_code = next(iter(current_prices))

    first_intraday_minutes = intraday_by_code[first_code]

    # 첫 번째 종목의 DB 과거 종가 목록을 가져온다.
    # 해당 종목의 종가가 없으면 빈 리스트를 반환한다.
    first_daily_closes = price_history.get(first_code, [])

    # 오늘 그래프에 사용할 현재가를 결정한다.
    # 장중이거나 분봉이 있으면 현재가를 사용하고,
    # 장이 끝났고 분봉도 없으면 오늘 현재가를 추가하지 않는다.
    first_today_price = resolve_today_price(
        current_prices[first_code]["price"],
        current_prices[first_code]["is_open"],
        first_intraday_minutes,
        first_daily_closes,
    )

    # 오늘 날짜의 종가가 DB에 이미 들어 있다면 중복되지 않도록 제거한다.
    first_daily_closes = dedupe_daily_closes(
        first_daily_closes,
        first_today_price,
        first_intraday_minutes,
    )

    # 과거 종가 목록과 오늘 분봉을 이용해 추이 설명을 만든다.
    # 예: 최근 5일 종가 + 현재가 추이
    telegram_message += (
        f"\n\n{describe_price_trend(first_daily_closes, first_intraday_minutes)}"
    )

    sent = 0  # 텔레그램으로 실제 전송에 성공한 건수를 센다.

    if send_telegram_message(telegram_message):
        sent += 1
        print("✅ 현재가 메시지를 텔레그램으로 전송했습니다!")
    else:
        print("❌ 현재가 메시지 전송에 실패했습니다.")

    # 4. 종목별 과거 종가와 오늘 분봉으로 그래프 생성 및 전송
    # current_prices.items(): {종목코드: 조회결과} 딕셔너리를 (code, info) 쌍으로 순회한다.
    for code, info in current_prices.items():

        # 해당 종목의 오늘 분봉을 가져온다.
        intraday_minutes = intraday_by_code[code]

        # 해당 종목의 DB 과거 종가 목록을 가져온다.
        daily_closes = price_history.get(code, [])

        if not daily_closes:
            # DB에 과거 종가가 없는 종목은 오늘 데이터만 그래프에 표시될 수 있다.
            print(f"⚠️ [{code}] DB에 저장된 과거 종가가 없습니다.")

        # 그래프에 사용할 오늘 현재가를 결정한다.
        today_price = resolve_today_price(
            info["price"],
            info["is_open"],
            intraday_minutes,
            daily_closes,
        )

        # 과거 종가(daily_closes)와 오늘 현재가(today_price),
        # 오늘 분봉(intraday_minutes)을 이용해 그래프를 만든다.
        chart_buffer = build_price_chart(
            daily_closes,
            today_price,
            intraday_minutes,
        )

        # send_telegram_photo()가 parse_mode="HTML"로 보내므로,
        # 종목명을 <b> 태그로 감싸면 굵게 표시된다.
        # html.escape()는 종목명에 HTML 특수문자가 있어도 태그 구조가 깨지지 않게 한다.
        # 텔레그램 캡션은 일반 텍스트와 달리 HTML 형식으로 전송된다.
        caption = (
            f"📈 <b>{html.escape(info['name'])}</b> ({code})\n"
            f"    {format_rate_badge(info['price'], info['rate'])}"
        )

        if send_telegram_photo(chart_buffer, caption):
            sent += 1
            print(f"🎉 [{code}] 추이 그래프를 텔레그램으로 전송했습니다!")
        else:
            print(f"❌ [{code}] 추이 그래프 전송에 실패했습니다.")

    # "하나도 못 보냈을 때만" 실패로 본다.
    # 일부 종목의 사진만 실패한 경우는 나머지가 정상적으로 도착했으므로 실패가 아니다.
    if sent == 0:
        print("❌ 텔레그램으로 아무것도 전송하지 못했습니다. 봇 토큰과 텔레그램 API 상태를 확인해 주세요.")
        return False

    return True


# if __name__ == "__main__": 은 "이 파일을 직접 실행했을 때만" 아래 코드를 실행하라는 뜻이다.
# 다른 스크립트가 `from notify_stock_price import send_price_notification`처럼
# 함수만 가져다 쓰는 경우에는 이 블록이 자동으로 실행되지 않는다.
if __name__ == "__main__":
    send_price_notification()
