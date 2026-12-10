# -*- coding: utf-8 -*-
"""
multi_paper.py
5개 전략을 '각각 독립된 2천만 가상계좌'로 동시에 페이퍼 트레이딩(총 1억 균등배분).
매 영업일 마감 후 한 번 실행하면 5개 계좌가 동시에 갱신되고, 성과를 비교 출력한다.
실행:  python src/multi_paper.py

상태: data/multi_paper_state.json  (전략별 계좌)
로그: data/multi_paper_log.csv
"""
import os
import json
import datetime as dt
import FinanceDataReader as fdr
import pandas as pd

from backtest import CostModel
from strategies import STRATEGIES
from engine import step_latest
import market_calendar
import universe

CAPITAL = 20_000_000      # 전략당 2천만 (총 1억을 5전략에 균등 배분)
WEIGHT = 0.10
MAX_POSITIONS = 10
TOP_N = 200               # 시총 상위 N (1000까지 가능하나 느려짐)
STATE_PATH = os.environ.get("PAPER_STATE_PATH", "data/multi_paper_state.json")
LOG_PATH = os.environ.get("PAPER_LOG_PATH", "data/multi_paper_log.csv")


def build_universe(top_n=TOP_N):
    """시총 상위 top_n 종목코드.

    유니버스 조회는 universe 모듈이 맡는다(FDR 캐시 CSV → KIS 마스터파일 → FDR 직접
    조회 순). GitHub 호스티드 러너(해외 IP)에서 KRX 직접 조회가 404로 막혀도 시총 상위
    200종목을 받아 온다. 모든 소스가 실패하면 universe 쪽에서 폴백 없이 중단한다 —
    유니버스가 시총 상위 200에서 15종목으로 바뀌면 5개 전략의 정의 자체가 달라지고
    (같은 이름의 '실험'이 아니다), 기존 보유 종목이 시세 딕셔너리에 없어 엔진이
    KeyError로 죽는다. 2026-06-30 이후 이 저장소의 페이퍼가 한 번도 갱신되지 않은
    원인이 정확히 이 은폐된 폴백이었다.
    """
    tickers = universe.build_universe(top_n=top_n)
    print(f"    시총 상위 {len(tickers)}종목 로드")
    return tickers


def build_regime(start):
    """코스피(KS11)가 200일선 위면 True(매수허용). 미래참조 방지로 shift(1)."""
    try:
        idx = fdr.DataReader("KS11", start)
        ma200 = idx["Close"].rolling(200).mean()
        regime = (idx["Close"] > ma200).shift(1)
        regime.index = pd.to_datetime(regime.index)
        return regime.ffill()
    except Exception as e:
        print(f"    레짐 계산 실패({e}) → 필터 미적용(항상 매수허용)")
        return None


def load_all_states():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_all_states(states):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(states, f, ensure_ascii=False, indent=2)


def main():
    start = (dt.date.today() - dt.timedelta(days=500)).strftime("%Y-%m-%d")
    print(f"[1] 시세 로드 (최근 500일)...")
    data = {}
    for t in build_universe():
        try:
            df = fdr.DataReader(t, start)
            if not df.empty and len(df) > 130:
                data[t] = df[["Open", "High", "Low", "Close", "Volume"]]
        except Exception:
            pass
    if not data:
        print("시세 로드 실패 — 상태를 건드리지 않고 실패로 끝낸다.")
        raise SystemExit(1)
    latest_date = max(df.index.max() for df in data.values()).date()
    latest = str(latest_date)

    # 2026-12-10: cron 지연으로 장중(09:34 KST)에 시작된 실행이 '오늘'의 반쪽 봉으로
    # 상태를 갱신해 버리는 것을 막는다. 갱신하면 그날 페이퍼가 잘못된 값으로 고정되고
    # 마감 후 정규 실행은 '이미 처리된 거래일'로 건너뛴다.
    if not market_calendar.bar_is_final(latest_date):
        print(f"    최신 봉 {latest}이 아직 장중 값이다(확정 전) — 상태를 갱신하지 않고 건너뛴다.")
        print("    장 마감(15:30 KST) 이후 실행하면 그날 봉으로 갱신된다.")
        return

    # 시장 레짐 점검 (하락장이면 신규 매수 차단)
    regime = build_regime(start)
    regime_ok_today = True
    if regime is not None:
        rr = regime.loc[regime.index <= pd.Timestamp(latest)]
        regime_ok_today = bool(rr.iloc[-1]) if len(rr) else True
    print(f"    시장 레짐: {'상승장(매수 허용)' if regime_ok_today else '하락장(신규 매수 차단)'}")

    states = load_all_states()
    cost = CostModel()
    all_logs = []
    summary = []

    print(f"[2] 기준일 {latest} — 5개 전략 동시 갱신\n")
    for s in STRATEGIES:
        st = states.get(s.name) or {"cash": CAPITAL, "positions": {}, "last_date": None, "equity_history": []}
        if st.get("last_date") == latest:
            print(f"   [{s.name}] 이미 처리된 거래일 — 건너뜀")
        else:
            actions, st, equity, _ = step_latest(data, s, st, cost, WEIGHT, MAX_POSITIONS, regime_ok=regime_ok_today)
            states[s.name] = st
            for a in actions:
                all_logs.append({"date": latest, "strategy": s.name, **a})
            if actions:
                acts = ", ".join(f"{a['action']} {a['ticker']}" for a in actions)
                print(f"   [{s.name}] {acts}")
            else:
                print(f"   [{s.name}] 매매 없음")

        st = states[s.name]
        eq = st["equity_history"][-1][1] if st.get("equity_history") else st["cash"]
        summary.append({"전략": s.name, "보유종목": len(st["positions"]),
                        "총자산": f"{eq:,.0f}", "누적수익_%": round((eq / CAPITAL - 1) * 100, 2)})

    save_all_states(states)
    if all_logs:
        header = not os.path.exists(LOG_PATH)
        os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
        pd.DataFrame(all_logs).to_csv(LOG_PATH, mode="a", header=header, index=False, encoding="utf-8-sig")

    print("\n[3] 전략별 성과 비교:")
    print(pd.DataFrame(summary).sort_values("누적수익_%", ascending=False).to_string(index=False))
    print("\n   * 매 영업일 실행해 누적하세요. 6~8주 뒤 가장 견고한 전략을 데이터로 고릅니다.")


if __name__ == "__main__":
    main()
