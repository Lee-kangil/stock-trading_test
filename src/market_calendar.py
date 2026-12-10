# -*- coding: utf-8 -*-
"""
market_calendar.py
KRX '확정된 일봉' 판정 — 장중 실행 가드.

paper_report.yml의 cron(16:05~19:00 KST)이 GitHub Actions 큐 지연으로 다음 날
장중(2026-12-10 09:34 KST, 실행 48440902537)에 시작되는 일이 있다. 그 시간에
데이터를 읽으면 '오늘' 일봉이 아직 장중 현재가인 반쪽 봉이라, 그 값으로 상태를
갱신하면 하루치 페이퍼가 망가지고 다음 정규 실행은 '이미 처리된 거래일'로 건너뛴다.

그래서
  - 워크플로우 가드 잡(paper_report.yml)이 평일 08:30~15:40 KST에 시작된 실행을
    통째로 건너뛰고,
  - 스크립트(multi_paper.py / report.py)도 확정되지 않은 봉으로 상태·리포트를
    쓰지 않는다.

정규장 09:00~15:30 KST, 동시호가·정산 여유를 두어 08:30~15:40을 '확정 전'으로 본다.
"""
import datetime as dt
import os
import sys

KST = dt.timezone(dt.timedelta(hours=9))
OPEN = dt.time(8, 30)      # 개장 전 동시호가·예상체결가가 붙기 시작하는 시각
CLOSE = dt.time(15, 40)    # 정규장 15:30 마감 + 10분 여유


def now_kst():
    """현재 시각(KST). 테스트용으로 TRADING_NOW_KST=2026-12-10T16:10 로 고정할 수 있다."""
    forced = os.environ.get("TRADING_NOW_KST")
    if forced:
        parsed = dt.datetime.fromisoformat(forced)
        return parsed.replace(tzinfo=KST) if parsed.tzinfo is None else parsed
    return dt.datetime.now(KST)


def in_market_hours(now=None):
    """평일 08:30~15:40 KST — 오늘 일봉이 아직 확정되지 않은 구간."""
    n = now or now_kst()
    return n.weekday() < 5 and OPEN <= n.time() < CLOSE


def bar_is_final(bar_date, now=None):
    """해당 날짜의 일봉이 확정되었는가. '오늘' 봉은 장 마감 전이면 미확정."""
    n = now or now_kst()
    return not (bar_date == n.date() and in_market_hours(n))


def main():
    n = now_kst()
    print(f"KST 현재 {n:%Y-%m-%d %H:%M} ({'평일' if n.weekday() < 5 else '주말'})")
    print(f"  장중(확정 전) 구간: {in_market_hours(n)}")
    print(f"  오늘 봉 확정 여부: {bar_is_final(n.date(), n)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
