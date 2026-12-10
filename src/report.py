# -*- coding: utf-8 -*-
"""
report.py
페이퍼 트레이딩 현황을 HTML 리포트로 생성한다.
- KIS 실제 모의계좌 잔고(잔고조회 API) + 로컬 5전략(multi_paper_state.json)
- 종목별: 보유수량·진입가/매입가·현재가·등락률·평가손익·수익률
실행:  python src/report.py  → data/report_YYYYMMDD.html (+ report_latest.html)
"""
import os
import json
import datetime as dt
import FinanceDataReader as fdr

import market_calendar
import universe

LOCAL_STATE = "data/multi_paper_state.json"
LIVE_STATE = "data/live_state.json"
CAP_LOCAL = 20_000_000
CAP_KIS = 100_000_000
OUT_DIR = "data"


def name_map():
    """종목코드 → 종목명. KRX 직접 조회가 404로 막힌 러너에서도 이름이 나오도록 universe를 쓴다."""
    return universe.name_map()


def latest_prices(tickers):
    """종목별 (현재가, 전일대비%)·종목별 마지막 봉 날짜·시장 최신 거래일을 돌려준다."""
    res = {}
    latest = None
    last_dates = []
    start = (dt.date.today() - dt.timedelta(days=12)).strftime("%Y-%m-%d")
    for t in tickers:
        try:
            df = fdr.DataReader(t, start)
            if len(df) >= 2:
                cur, prev = float(df["Close"].iloc[-1]), float(df["Close"].iloc[-2])
                res[t] = (cur, (cur / prev - 1) * 100)
            elif len(df) == 1:
                res[t] = (float(df["Close"].iloc[-1]), 0.0)
            if len(df):
                d = df.index.max().date()
                latest = d if latest is None or d > latest else latest
                # 확정된 마지막 봉 날짜(오늘 장중 반쪽 봉은 건너뛴다)
                final = next((x.date() for x in reversed(df.index)
                              if market_calendar.bar_is_final(x.date())), None)
                if final:
                    last_dates.append(final)
        except Exception:
            pass
    return res, (latest.isoformat() if latest else None), last_dates


def index_last_date():
    """보유 종목이 0개일 때(2026-12-10 리셋 직후) 기준 거래일을 잡는 폴백.

    로컬 5전략에 보유 종목이 없으면 latest_prices()가 조회할 종목이 없어 시장 최신
    거래일을 알 수 없고, 아래 게시 가드가 '최신 거래일 확인 불가'로 리포트를 아예
    만들지 않는다. 그때 코스피(KS11)의 확정 봉 날짜를 시장 기준일로 쓴다.
    상태 파일을 읽기만 하므로 매매 로직·수치는 바뀌지 않는다.
    """
    try:
        start = (dt.date.today() - dt.timedelta(days=20)).strftime("%Y-%m-%d")
        df = fdr.DataReader("KS11", start)
        finals = [x.date() for x in df.index if market_calendar.bar_is_final(x.date())]
        return max(finals) if finals else None
    except Exception as e:
        print(f"[리포트] 지수 기준일 조회 실패({e})")
        return None


def _cls(x):
    return "pos" if x >= 0 else "neg"


def kis_real_block(bal, names, prices):
    cash = bal.get("cash", 0.0)
    rows = ""
    hold = 0.0
    for p in sorted(bal.get("positions", []), key=lambda x: -x["eval_amt"]):
        hold += p["eval_amt"]
        chg = prices.get(p["code"], (p["cur_price"], 0.0))[1]
        rows += (f"<tr><td>{p['code']}</td><td>{p['name'] or names.get(p['code'], p['code'])}</td>"
                 f"<td class='r'>{p['qty']:,}</td><td class='r'>{p['avg_price']:,.0f}</td>"
                 f"<td class='r'>{p['cur_price']:,.0f}</td><td class='r {_cls(chg)}'>{chg:+.2f}%</td>"
                 f"<td class='r'>{p['eval_amt']:,.0f}</td><td class='r {_cls(p['pnl'])}'>{p['pnl']:+,.0f}</td>"
                 f"<td class='r {_cls(p['ret_pct'])}'>{p['ret_pct']:+.2f}%</td></tr>")
    equity = cash + hold
    ret = (equity / CAP_KIS - 1) * 100
    head = (f"<h3>듀얼모멘텀 (KIS 실제 모의계좌) "
            f"<span class='sub'>총평가 {equity:,.0f} <span class='{_cls(ret)}'>({ret:+.2f}%)</span> "
            f"· 보유 {len(bal.get('positions', []))}종목 · 예수금 {cash:,.0f}</span></h3>")
    if not bal.get("positions"):
        return head + "<p class='muted'>보유 종목 없음(현금 보유)</p>"
    return head + ("<table><tr><th>코드</th><th>종목명</th><th>수량</th><th>매입가</th>"
                   "<th>현재가</th><th>등락률</th><th>평가금액</th><th>평가손익</th><th>수익률</th></tr>"
                   + rows + "</table>")


def strat_block(title, positions, prices, names, capital, cash):
    holdval = 0.0
    rows = ""
    for code, pos in sorted(positions.items()):
        cur, chg = prices.get(code, (pos["entry_price"], 0.0))
        shares = pos["shares"]
        val = shares * cur
        holdval += val
        pnl = (cur - pos["entry_price"]) * shares
        ret = (cur / pos["entry_price"] - 1) * 100
        rows += (f"<tr><td>{code}</td><td>{names.get(code, code)}</td>"
                 f"<td class='r'>{shares:,}</td><td class='r'>{pos['entry_price']:,.0f}</td>"
                 f"<td class='r'>{cur:,.0f}</td><td class='r {_cls(chg)}'>{chg:+.2f}%</td>"
                 f"<td class='r'>{val:,.0f}</td><td class='r {_cls(pnl)}'>{pnl:+,.0f}</td>"
                 f"<td class='r {_cls(ret)}'>{ret:+.2f}%</td></tr>")
    equity = cash + holdval
    tot_ret = (equity / capital - 1) * 100
    head = (f"<h3>{title} <span class='sub'>총자산 {equity:,.0f} "
            f"<span class='{_cls(tot_ret)}'>({tot_ret:+.2f}%)</span> · 보유 {len(positions)}종목 · 현금 {cash:,.0f}</span></h3>")
    if not positions:
        return head + "<p class='muted'>보유 종목 없음</p>"
    return head + ("<table><tr><th>코드</th><th>종목명</th><th>수량</th><th>진입가</th>"
                   "<th>현재가</th><th>등락률</th><th>평가금액</th><th>평가손익</th><th>수익률</th></tr>"
                   + rows + "</table>")


def main():
    today = dt.date.today().strftime("%Y-%m-%d")
    local = json.load(open(LOCAL_STATE, encoding="utf-8")) if os.path.exists(LOCAL_STATE) else {}

    tickers = set()
    for st in local.values():
        tickers |= set(st.get("positions", {}).keys())

    # KIS 실제 잔고 시도
    kis_bal = None
    try:
        import kis_api
        if kis_api.APP_KEY:
            kis_bal = kis_api.get_balance_parsed()
            tickers |= {p["code"] for p in kis_bal.get("positions", [])}
            print(f"[리포트] KIS 실제 잔고 조회 성공: 보유 {len(kis_bal['positions'])}종목")
    except Exception as e:
        print(f"[리포트] KIS 실잔고 조회 실패({e}) → 로컬 추정으로 대체")

    print(f"[리포트] {len(tickers)}종목 시세 조회 중...")
    names = name_map()
    prices, market_date, last_dates = latest_prices(tickers)
    # 2026-12-10 리셋: 보유 종목이 하나도 없으면 종목 시세로는 기준 거래일을 못 잡는다.
    # 그 경우에만 코스피 지수의 확정 봉으로 시장 기준일을 대신한다.
    if not tickers:
        idx_date = index_last_date()
        market_date = idx_date.isoformat() if idx_date else None
        last_dates = [idx_date] if idx_date else []

    # 2026-12-03: 상태가 시장의 최신 거래일까지 갱신되지 않았으면 게시하지 않는다.
    # multi_paper.py가 실패한 날에도 이 스크립트가 끝까지 돌아, 2026-06-30에 멈춘
    # 보유종목에 당일 시세만 입힌 표를 GitHub Pages에 계속 덮어썼다(워크플로가 그
    # 실패를 success로 보고했기 때문). 오늘 갱신되지 않은 상태는 숫자가 틀리므로
    # 실패로 끝내 docs/를 건드리지 않는다.
    if local:
        state_last = max((st.get("last_date") or "" for st in local.values()), default="")
        if not market_date:
            print("[리포트] 시세를 한 종목도 받지 못해 최신 거래일을 확인할 수 없다 — 게시하지 않는다.")
            raise SystemExit(1)
        # 2026-12-10: '오늘' 봉이 아직 장중 값이면(확정 전) 그것을 최신 거래일로 치지 않는다.
        # 그래야 장중에 시작된 지연 실행이 정상 게시를 실패로 만들지 않는다.
        final_dates = [d for d in last_dates if market_calendar.bar_is_final(d)]
        market_final = max(final_dates).isoformat() if final_dates else None
        if market_final is None:
            print("[리포트] 확정된 시세를 한 종목도 받지 못해 최신 거래일을 확인할 수 없다 — 게시하지 않는다.")
            raise SystemExit(1)
        if market_final < market_date:
            print(f"[리포트] {market_date} 봉은 아직 확정 전(장중 값)이다 — 상태 기준일 {market_final}로 본다.")
        if state_last < market_final:
            print(f"[리포트] 상태 마지막 처리일 {state_last or '없음'} < 시장 최신 거래일 {market_final}")
            print("[리포트] 오늘 갱신되지 않은 상태다 — 잘못된 수치를 게시하지 않고 중단한다.")
            raise SystemExit(1)

    blocks = ""
    blocks += "<h2>KIS 모의계좌 (실제 잔고)</h2>"
    if kis_bal is not None:
        blocks += kis_real_block(kis_bal, names, prices)
    elif os.path.exists(LIVE_STATE):
        live = json.load(open(LIVE_STATE, encoding="utf-8"))
        blocks += "<p class='muted'>※ API 조회 실패 — 로컬 추정값</p>"
        blocks += strat_block("듀얼모멘텀(로컬추정)", live.get("positions", {}), prices, names,
                              CAP_KIS, live.get("cash", CAP_KIS))
    else:
        blocks += "<p class='muted'>KIS 데이터 없음</p>"

    blocks += "<h2>로컬 5전략 비교 (각 2천만)</h2>"
    order = sorted(local.keys(),
                   key=lambda k: (local[k].get("equity_history", [[None, CAP_LOCAL]])[-1][1]),
                   reverse=True)
    for nm in order:
        st = local[nm]
        blocks += strat_block(nm, st.get("positions", {}), prices, names,
                              CAP_LOCAL, st.get("cash", CAP_LOCAL))

    html = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<title>트레이딩 리포트 {today}</title>
<style>
body{{font-family:'Malgun Gothic',sans-serif;margin:24px;color:#222;background:#fafafa}}
h1{{color:#1F3A5F}} h2{{color:#2E75B6;border-bottom:2px solid #2E75B6;padding-bottom:4px;margin-top:28px}}
h3{{margin:18px 0 6px}} .sub{{font-size:13px;font-weight:normal;color:#555}}
table{{border-collapse:collapse;width:100%;background:#fff;margin-bottom:8px;font-size:13px}}
th,td{{border:1px solid #ddd;padding:6px 8px}} th{{background:#1F3A5F;color:#fff}}
.r{{text-align:right}} .pos{{color:#c0392b}} .neg{{color:#1f6fb2}} .muted{{color:#999}}
</style></head><body>
<h1>트레이딩 현황 리포트</h1>
<p class="muted">생성: {today} · 등락률=전일대비 · 빨강=이익/상승, 파랑=손실/하락</p>
{blocks}
</body></html>"""

    os.makedirs(OUT_DIR, exist_ok=True)
    for fn in [f"{OUT_DIR}/report_{today}.html", f"{OUT_DIR}/report_latest.html"]:
        with open(fn, "w", encoding="utf-8") as f:
            f.write(html)
    print(f"[리포트] 저장 완료 -> {OUT_DIR}/report_{today}.html")


if __name__ == "__main__":
    main()
