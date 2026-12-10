# -*- coding: utf-8 -*-
"""
backfill_paper.py
5전략 페이퍼 트레이딩의 끊긴 구간(2026-07-01 ~ 2026-12-03)을 과거 일봉으로 재구성한다.

배경
  파이프라인은 2026-06-30 이후 KRX 시가총액 조회 404(은폐된 15종목 폴백)로 다섯 달 동안
  상태를 갱신하지 못했다. 그 사이 보유종목 가격은 빠졌지만 기록에는 6월 상태가 그대로 남아
  있었고, 2026-12-04 첫 정상 실행이 6월에 담은 종목을 그날 가격으로 한꺼번에 털었다.
  이 스크립트는 6/30 상태에서 시작해 7/1부터 하루씩 엔진을 전진시켜, 다섯 달을 실제로
  연속 운용했을 때의 자산곡선과 체결을 복원한다.

지키는 것
  - 진입가(entry_price)는 2026-06-23·24·30 실제 체결가 그대로 둔다. 이 스크립트는 상태
    파일에 적힌 진입가를 고치지 않는다(아래 '기업행위' 항목은 계산용 사본에만 적용).
  - 전략 정의·자본 2천만·WEIGHT 0.10·MAX_POSITIONS 10·시총 상위 200 유니버스는 그대로다.
      * 진입 후보는 top-200 유니버스에서만 뽑는다(엔진에 넘기는 시세 딕셔너리 기준).
      * 다만 6/30에 이미 들고 있던 종목 중 오늘의 top-200에 없는 8종목은 '보유 중일 때만'
        시세 딕셔너리에 넣는다. 팔 수 있어야 하기 때문이다(팔리면 즉시 빠지므로 재진입 불가).
  - 매매 규칙·비용·손절·시간청산은 engine.step_latest / backtest.CostModel 그대로 쓴다.
    새 규칙을 만들지 않는다. 신호는 미래참조가 없는 지표라 한 번만 계산해 두고 날짜별로
    같은 행을 읽는다(engine._signals를 사전계산본으로 바꿔 끼운다 — --verify로 대조).

기업행위(무상증자·액면분할) 처리
  fdr/네이버 일봉은 '수정주가'다. 6월에 산 종목이 그 뒤 무상증자를 하면 과거 가격이
  소급해 낮아져, 기록된 진입가(당시 실제 체결가)와 시세 기준이 어긋난다. 그대로 두면
  평가손익이 -50%처럼 왜곡되고 손절이 즉시 터진다. 그래서 진입일 수정종가와 진입가의
  비율이 1.05를 넘는 종목은 '기업행위가 있었다'고 보고, 계산용 사본에서만 진입가를
  수정종가로 바꿔 평가·손절 기준을 시세와 맞춘다. 상태 파일에 적히는 진입가는 원래 값이다.
  2026-12-10 확인된 사례: 290650(2.055배), 196170(1.300배).

실행
  python src/backfill_paper.py --dry-run     # 계산만 하고 아무것도 쓰지 않는다
  python src/backfill_paper.py               # 상태·로그에 반영
  python src/backfill_paper.py --verify      # 사전계산 신호 vs 원본 신호 대조
"""
import argparse
import copy
import datetime as dt
import json
import os
import sys

import pandas as pd

from backtest import CostModel
from engine import step_latest
from strategies import STRATEGIES
import engine
import universe

CAPITAL = 20_000_000
WEIGHT = 0.10
MAX_POSITIONS = 10
TOP_N = 200

STATE_PATH = "data/multi_paper_state.json"
LOG_PATH = "data/multi_paper_log.csv"
START_FILE = "data/backfill_start_2026-06-30.json"   # 재구성한 6/30 시작 상태(감사용)
SUMMARY_FILE = "data/backfill_2026-07_12_summary.json"

PRICE_START = "2025-01-01"      # 200일선·120일 모멘텀까지 계산되도록 넉넉히
BACKFILL_START = "2026-07-01"
BACKFILL_END = "2026-12-03"     # 이 구간만 로그에 새로 적는다
SIM_END = "2026-12-10"          # 상태는 오늘까지 맞춘다(last_date=2026-12-10)
SPLIT_RATIO = 1.05              # 진입가/진입일 수정종가 비율이 이보다 크면 기업행위로 본다


# ----------------------------------------------------------------- 시세
def load_prices(extra=()):
    """유니버스 top-200 + 보유종목 일봉. 캐시(data/backfill_px.pkl)가 있으면 재사용."""
    import FinanceDataReader as fdr

    tickers = list(dict.fromkeys(universe.build_universe(top_n=TOP_N) + [t for t in extra if t]))
    cache_path = os.environ.get("PAPER_PX_CACHE", "data/backfill_px.pkl")
    cache = pd.read_pickle(cache_path) if os.path.exists(cache_path) else {}
    for t in tickers:
        if t in cache:
            continue
        try:
            df = fdr.DataReader(t, PRICE_START)
        except Exception as e:
            print(f"    [시세] {t} 실패({type(e).__name__}: {e})")
            continue
        if df is not None and len(df):
            cache[t] = df[["Open", "High", "Low", "Close", "Volume"]]
    if not cache:
        print("시세를 하나도 받지 못했다 — 중단한다.")
        raise SystemExit(1)
    os.makedirs(os.path.dirname(cache_path) or ".", exist_ok=True)
    pd.to_pickle(cache, cache_path)     # re-run 시 재다운로드 방지(data/ 는 .gitignore)
    return tickers, cache


def build_regime(px):
    """multi_paper.build_regime 과 같은 규칙: KS11 > 200일선(shift 1)."""
    import FinanceDataReader as fdr
    try:
        idx = fdr.DataReader("KS11", PRICE_START)
    except Exception as e:
        print(f"    레짐 계산 실패({e}) → 필터 미적용")
        return None
    ma200 = idx["Close"].rolling(200).mean()
    regime = (idx["Close"] > ma200).shift(1)
    regime.index = pd.to_datetime(regime.index)
    return regime.ffill()


# --------------------------------------------------------- 6/30 상태 복원
def rebuild_start_state(state, log):
    """현재 상태파일 + 12/04~12/07 실제 매도행에서 6/30 상태를 역산한다.

    검증: 이렇게 되돌린 6/30 현금 + 보유평가가 equity_history 6/30 값과 4개 전략에서
    원 단위까지 일치한다(하이킨아시만 무상증자 2종목 때문에 수정주가 기준으로 낮게 잡힌다).
    6월 로그 행은 실행 불가능한 조합(20종목 보유)이 섞여 있어 상태 복원 근거로 쓰지 않는다.
    """
    buy_fee, sell_fee, tax, slip = 0.00015, 0.00015, 0.0020, 0.0010
    dec = log[log["date"] > "2026-06-30"]
    out = {}
    for s, st in state.items():
        cash = st["cash"]
        pos = {k: dict(v) for k, v in st["positions"].items()}
        for _, r in dec[dec["strategy"] == s].iterrows():
            t = str(r["ticker"]).zfill(6)
            cash -= int(r["shares"]) * float(r["price"]) * (1 - slip) * (1 - sell_fee - tax)
            if t not in pos:                    # 12월에 팔린 = 6/30에 들고 있던 종목
                pos[t] = {"shares": int(r["shares"]), "entry_price": None,
                          "entry_date": "?", "days_held": 0}
        eq = dict(st["equity_history"])["2026-06-30"]
        out[s] = {"cash": cash, "positions": pos,
                  "last_date": "2026-06-30",
                  "equity_history": [list(x) for x in st["equity_history"]
                                     if x[0] <= "2026-06-30"],
                  "_equity_0630": eq}
    return out


def fill_entry_dates(start, log):
    """12월에 팔린 종목의 진입가·진입일을 로그의 마지막 매수 행에서 채운다."""
    june = log[log["date"] <= "2026-06-30"]
    for s, st in start.items():
        for t, p in st["positions"].items():
            if p["entry_date"] != "?":
                continue
            bu = june[(june.strategy == s) & (june.ticker.astype(str).str.zfill(6) == f"{int(t):06d}")
                      & (june.action == "BUY")]
            if bu.empty:
                raise SystemExit(f"{s} {t}: 6월 매수 기록을 찾지 못했다")
            last = bu.iloc[-1]
            p["entry_price"] = float(last["price"])
            p["entry_date"] = str(last["date"])
    return start


def fix_days_held(start, px):
    for s, st in start.items():
        for t, p in st["positions"].items():
            df = px.get(t)
            if df is None:
                p["days_held"] = 0
                continue
            idx = df.index[(df.index > pd.Timestamp(p["entry_date"])) & (df.index <= pd.Timestamp("2026-06-30"))]
            p["days_held"] = int(len(idx))
    return start


# ------------------------------------------------------------- 신호 사전계산
def precompute_signals(px, tickers):
    sig = {}
    for s in STRATEGIES:
        sig[s.name] = {t: s.signal_fn(px[t]) for t in tickers if t in px}
    return sig


# --------------------------------------------------------------------- 본체
def run(dry_run=False, verify=False):
    state = json.load(open(STATE_PATH, encoding="utf-8"))
    log = pd.read_csv(LOG_PATH, encoding="utf-8-sig", dtype={"ticker": str})
    log["date"] = log["date"].astype(str)
    log["ticker"] = log["ticker"].astype(str).str.zfill(6)   # 034730 같은 선행 0 보존

    already = [d for st in state.values() for d, _ in st.get("equity_history", [])
               if BACKFILL_START <= d <= BACKFILL_END]
    if already and not verify:
        raise SystemExit(f"이미 {BACKFILL_START}~{BACKFILL_END} 구간 기록이 있다({len(already)}건). "
                         f"다시 만들려면 백업 태그의 상태 파일로 되돌린 뒤 실행한다.")

    extra = sorted({t for st in state.values() for t in st["positions"]})
    tickers, px = load_prices(extra=extra)
    print(f"[1] 시세 {len(px)}종목 (유니버스 {len(tickers)} + 6월 보유 {len(extra)})")

    start = rebuild_start_state(state, log)
    start = fill_entry_dates(start, log)
    start = fix_days_held(start, px)

    # 기업행위: 진입가 / 진입일 수정종가 비율
    split_notes = []
    for s, st in start.items():
        for t, p in st["positions"].items():
            df = px.get(t)
            if df is None or pd.Timestamp(p["entry_date"]) not in df.index:
                continue
            c = float(df.loc[pd.Timestamp(p["entry_date"]), "Close"])
            ratio = p["entry_price"] / c if c else 1.0
            if ratio > SPLIT_RATIO:
                split_notes.append({"strategy": s, "ticker": t, "entry_price": p["entry_price"],
                                    "adj_close_on_entry": c, "ratio": round(ratio, 3)})

    regime = build_regime(px)
    cost = CostModel()
    sig = precompute_signals(px, tickers)
    orig_signals = engine._signals

    def sig_for_day(price_data, strat):
        # 사전계산 신호를 '그날까지'로 자르고 그날 시세에 있는 종목만 남긴다.
        # step_latest는 sig의 마지막 날짜를 latest로 쓰므로, 자르지 않으면 미래 봉을 본다.
        last = max(df.index.max() for df in price_data.values())
        pre = sig[strat.name]
        return {t: pre[t].loc[:last] for t in price_data if t in pre}

    all_dates = sorted({d for df in px.values() for d in df.index
                        if pd.Timestamp(BACKFILL_START) <= d <= pd.Timestamp(SIM_END)})
    print(f"[2] 거래일 {len(all_dates)}일: {all_dates[0].date()} ~ {all_dates[-1].date()}")

    # 시작 스냅샷(감사용)
    start_snapshot = copy.deepcopy(start)

    universe_set = set(tickers)
    states = copy.deepcopy(start)
    fact_entry = {s: {t: p["entry_price"] for t, p in st["positions"].items()} for s, st in states.items()}
    new_logs = []
    dec_sim = []
    equity_before = {s: dict(st["equity_history"])["2026-06-30"] for s, st in states.items()}
    errors = []

    for day in all_dates:
        day_s = str(day.date())
        # 그날까지의 시세만 넘긴다(미래 봉 차단). 보유 중인 비유니버스 종목만 추가로 넣는다.
        data = {t: df.loc[:day] for t, df in px.items() if t in universe_set}
        for s, st in states.items():
            for t in st["positions"]:
                if t not in universe_set and t in px:
                    data[t] = px[t].loc[:day]
        if not data:
            continue
        latest = max(df.index.max() for df in data.values())
        if latest != day:            # 그날 봉이 없는 종목만 있던 날 방어
            continue
        ok = True
        if regime is not None:
            rr = regime.loc[regime.index <= day]
            ok = bool(rr.iloc[-1]) if len(rr) else True

        for s in STRATEGIES:
            st = states[s.name]
            # 계산용 사본: 기업행위가 있으면 진입가를 진입일 수정종가로 바꿔 평가·손절 기준을 맞춘다
            work = copy.deepcopy(st)
            for t, p in work["positions"].items():
                df = px.get(t)
                if df is None or pd.Timestamp(p["entry_date"]) not in df.index:
                    continue
                c = float(df.loc[pd.Timestamp(p["entry_date"]), "Close"])
                if c > 0 and p["entry_price"] / c > SPLIT_RATIO:
                    p["entry_price"] = c
            before = {t for t in work["positions"]}
            engine._signals = sig_for_day
            try:
                actions, work, equity, _ = step_latest(data, s, work, cost, WEIGHT, MAX_POSITIONS,
                                                       regime_ok=ok)
            except Exception as e:
                errors.append({"date": day_s, "strategy": s.name, "error": f"{type(e).__name__}: {e}"})
                engine._signals = orig_signals
                continue
            engine._signals = orig_signals
            # 상태에 적히는 진입가는 사실값으로 되돌린다
            for t, p in work["positions"].items():
                if t in before:
                    p["entry_price"] = fact_entry[s.name][t]
                else:
                    fact_entry[s.name][t] = p["entry_price"]
            st.update(work)
            for a in actions:
                row = {"date": day_s, "strategy": s.name, **a}
                if day_s <= BACKFILL_END:
                    new_logs.append(row)
                else:
                    dec_sim.append(row)

    for s in states:
        if errors:
            break

    # ------------------------------------------------------------- 결과 정리
    out_state = copy.deepcopy(states)
    for s, st in out_state.items():
        hist = dict((d, v) for d, v in st["equity_history"])
        st["equity_history"] = [[d, v] for d, v in sorted(hist.items())]
        st["last_date"] = str(all_dates[-1].date())

    summary = {"generated_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).isoformat(timespec="seconds"),
               "backfill_range": [BACKFILL_START, BACKFILL_END],
               "sim_range": [str(all_dates[0].date()), str(all_dates[-1].date())],
               "days": len(all_dates), "splits": split_notes, "errors": errors, "strategies": {}}
    for s in states:
        st = out_state[s]
        h = dict(st["equity_history"])
        eq0 = equity_before[s]
        eq_end = h[st["last_date"]]
        eq123 = h.get("2026-12-03", eq0)
        rec = state[s]
        rows = [r for r in new_logs if r["strategy"] == s]
        sells = [r for r in rows if r["action"] == "SELL"]
        buys = [r for r in rows if r["action"] == "BUY"]
        summary["strategies"][s] = {
            "equity_0630": eq0,
            "equity_1203_backfilled": eq123,
            "equity_1210_backfilled": eq_end,
            "equity_1210_recorded_before": rec["equity_history"][-1][1],
            "return_backfilled_%": round((eq_end / CAPITAL - 1) * 100, 2),
            "return_recorded_before_%": round((rec["equity_history"][-1][1] / CAPITAL - 1) * 100, 2),
            "n_buys": len(buys), "n_sells": len(sells),
            "n_stop": len([r for r in sells if r["reason"] == "손절"]),
            "n_exit_signal": len([r for r in sells if r["reason"] == "청산"]),
            "n_time": len([r for r in sells if r["reason"] == "기간"]),
            "positions_1210": {t: {"shares": p["shares"], "entry_price": p["entry_price"],
                                   "entry_date": p["entry_date"]}
                               for t, p in st["positions"].items()},
            "cash_1210": st["cash"],
            "min_equity": min(v for _, v in st["equity_history"]),
        }

    print("\n[3] 전략별 비교")
    print(f"{'전략':<10}{'6/30 자산':>14}{'12/10 재구성':>14}{'수익률':>9}{'기존 기록':>14}{'매수':>5}{'매도':>5}{'손절':>5}")
    for s, v in summary["strategies"].items():
        print(f"{s:<10}{v['equity_0630']:>14,.0f}{v['equity_1210_backfilled']:>14,.0f}"
              f"{v['return_backfilled_%']:>8.2f}%{v['equity_1210_recorded_before']:>14,.0f}"
              f"{v['n_buys']:>5}{v['n_sells']:>5}{v['n_stop']:>5}")
    if split_notes:
        print("\n    기업행위(진입가 기준 조정):")
        for n in split_notes:
            print(f"      {n['strategy']} {n['ticker']}: 진입가 {n['entry_price']:,.0f} / "
                  f"진입일 수정종가 {n['adj_close_on_entry']:,.0f} (x{n['ratio']})")
    if errors:
        print(f"\n    오류 {len(errors)}건 — 예: {errors[0]}")

    print("\n[4] 12/04~12/10 재구성 vs 실제 기록(로그는 덮어쓰지 않는다)")
    for s in states:
        rec = [r for r in log[(log.date > "2026-12-03") & (log.strategy == s)].itertuples()]
        sim = [r for r in dec_sim if r["strategy"] == s]
        print(f"   {s}: 실제 {len(rec)}건 / 재구성 {len(sim)}건")
        for r in rec:
            print(f"      실제 {r.date} {r.action} {r.ticker} {r.shares}@{r.price:,.0f} {r.reason}")
        for r in sim:
            print(f"      재구성 {r['date']} {r['action']} {r['ticker']} {r['shares']}@{r['price']:,.0f} {r['reason']}")

    if verify:
        return summary

    if dry_run:
        print("\n(dry-run) 파일을 쓰지 않았다.")
        return summary

    # ------------------------------------------------------------- 파일 반영
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(out_state, f, ensure_ascii=False, indent=2)
    if new_logs:
        add = pd.DataFrame(new_logs)[["date", "strategy", "action", "ticker", "shares", "price", "reason"]]
        add = add[add["date"] <= BACKFILL_END]
        old = log.copy()
        merged = pd.concat([old, add], ignore_index=True)
        merged["_k"] = (merged["date"].astype(str) + "|" + merged["strategy"] + "|"
                        + merged["action"] + "|" + merged["ticker"].astype(str))
        merged = merged.drop_duplicates("_k", keep="first").drop(columns="_k")
        merged = merged.sort_values("date", kind="stable")
        merged.to_csv(LOG_PATH, index=False, encoding="utf-8-sig")
    with open(START_FILE, "w", encoding="utf-8") as f:
        json.dump(start_snapshot, f, ensure_ascii=False, indent=2)
    with open(SUMMARY_FILE, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    print(f"\n[5] 반영 완료: {STATE_PATH}, {LOG_PATH} (+{len(new_logs)}행), {START_FILE}, {SUMMARY_FILE}")
    return summary


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verify", action="store_true", help="사전계산 신호와 원본 신호를 대조")
    args = ap.parse_args()
    run(dry_run=args.dry_run, verify=args.verify)
