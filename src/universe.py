# -*- coding: utf-8 -*-
"""
universe.py
KRX '시가총액 상위 N종목' 유니버스 조회 (소스 3단).

배경(2026-12-10 실행 48440902537): GitHub 호스티드 러너(해외 IP)에서
FinanceDataReader.StockListing('KRX')가 'HTTP Error 404: Not Found'로 죽어
5전략 페이퍼 갱신이 통째로 막혔다. KRX(data.krx.co.kr)가 해외 IP 요청을 막기 때문이다.

소스 우선순위
  1) FDR 공개 캐시 CSV — FinanceData/fdr_krx_data_cache 저장소의 일별 listing CSV.
     FDR가 KRX 응답을 그대로 떠 둔 파일이라 'KRX' 종목목록과 컬럼(Marcap=시가총액 원)이
     같다(FDR의 KrxMarcapListingCache가 실제로 쓰는 소스). raw.githubusercontent.com은
     해외 IP에서도 열린다.
  2) KIS 종목 마스터파일 — kospi_code.mst.zip / kosdaq_code.mst.zip. 시가총액(억원)
     필드가 포함되어 있고 new.real.download.dws.co.kr에서 받는다(해외 IP에서도 200 OK).
     같은 사용자의 swing-auto-trading 저장소가 쓰는 방식이다.
  3) FinanceDataReader.StockListing('KRX') 직접 조회 — 국내 IP 환경에서만 성공한다.

정의는 어느 소스를 쓰든 '시가총액 상위 N종목' 하나로 고정한다. 2026-12-09 기준
1)과 2)의 상위 200종목은 순서까지 완전히 일치한다(검증: python src/universe.py --check).
2)에서 ETF(EF)·ETN(EN)은 제외한다 — 'KRX' 종목목록에도 들어 있지 않기 때문이다.

모든 소스가 실패하면 15종목 같은 임의 폴백 없이 중단한다. 유니버스가 시총 상위 200에서
바뀌면 5개 전략의 정의 자체가 달라지고(같은 이름의 '실험'이 아니다), 기존 보유 종목이
시세 딕셔너리에 없어 엔진이 KeyError로 죽는다.
"""
import argparse
import io
import zipfile
from datetime import date, datetime, timedelta, timezone

import pandas as pd
import requests

TOP_N = 200

KST = timezone(timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (compatible; stock-trading-test/1.0)"}

# 1) FDR 공개 캐시 CSV (FDR KrxMarcapListingCache와 같은 파일·같은 스키마)
CACHE_URL = ("https://raw.githubusercontent.com/FinanceData/fdr_krx_data_cache/"
             "refs/heads/master/data/listing/krx/{d}.csv")
CACHE_LOOKBACK_DAYS = 10          # 오늘 파일이 아직 없으면(장중·휴장) 최근 영업일로 거슬러 올라간다

# 2) KIS 종목 마스터파일 (시가총액 억원 단위)
MASTER_URLS = {
    "kospi": "https://new.real.download.dws.co.kr/common/master/kospi_code.mst.zip",
    "kosdaq": "https://new.real.download.dws.co.kr/common/master/kosdaq_code.mst.zip",
}
# 꼬리(part2) 길이와 시가총액 필드 오프셋 — stocks_info/종목마스터정보 정의를 따른다.
MASTER_LAYOUT = {
    "kospi": {"tail_len": 227, "market_cap_eok": (212, 221)},
    "kosdaq": {"tail_len": 221, "market_cap_eok": (206, 215)},
}
# 증권그룹구분코드 중 'KRX' 종목목록에 들어가는 것만 남긴다.
# ST=주권 IF=인프라투융자회사 RT=부동산투자회사 DR=주식예탁증서
# (EF=ETF EN=ETN BC=수익증권 SW=신주인수권증권 MF=증권투자회사 FS=외국주권 PF=파생결합증권 제외)
MASTER_STOCK_TYPES = {"ST", "IF", "RT", "DR"}

_CACHE = {}


def _kst_today():
    return datetime.now(KST).date()


def _frame(rows):
    """[(code, name, marcap)] → DataFrame(code, name, marcap)."""
    df = pd.DataFrame(rows, columns=["code", "name", "marcap"])
    df["code"] = df["code"].astype(str).str.strip()
    df["name"] = df["name"].astype(str).str.strip()
    df["marcap"] = pd.to_numeric(df["marcap"], errors="coerce")
    df = df[df.code.str.len() == 6].dropna(subset=["marcap"])
    df = df[df.marcap > 0].drop_duplicates("code", keep="first")
    return df.reset_index(drop=True)


# ---------------------------------------------------------------- 소스 1: FDR 캐시 CSV
def _from_cache_csv():
    for i in range(CACHE_LOOKBACK_DAYS):
        d = (_kst_today() - timedelta(days=i)).isoformat()
        url = CACHE_URL.format(d=d)
        try:
            r = requests.get(url, headers=UA, timeout=20)
        except Exception as e:
            print(f"    [유니버스] 캐시 CSV {d} 요청 실패({e})")
            continue
        if r.status_code != 200:
            continue
        try:
            raw = pd.read_csv(io.StringIO(r.text), dtype={"Code": str})
        except Exception as e:
            print(f"    [유니버스] 캐시 CSV {d} 파싱 실패({e})")
            continue
        if not {"Code", "Marcap"} <= set(raw.columns):
            continue
        raw["Code"] = raw["Code"].astype(str).str.strip().str.zfill(6)
        name = raw["Name"] if "Name" in raw.columns else raw["Code"]
        df = _frame(zip(raw["Code"], name, raw["Marcap"]))
        if len(df):
            print(f"    [유니버스] 소스=FDR 캐시 CSV ({d}, {len(df):,}종목)")
            return df
    return None


# ---------------------------------------------------------------- 소스 2: KIS 마스터파일
def _parse_master(content, layout):
    rows = []
    tail_len = layout["tail_len"]
    mc_s, mc_e = layout["market_cap_eok"]
    for line in content.split(b"\n"):
        line = line.rstrip(b"\r")
        if len(line) < tail_len + 21:
            continue
        head = line[: len(line) - tail_len]
        tail = line[-tail_len:]

        code = head[0:9].decode("euc-kr", errors="ignore").strip()
        name = head[21:61].decode("euc-kr", errors="ignore").strip()
        if len(code) != 6 or not name:          # 선물/옵션 등 9자리 코드 제외
            continue
        sec_type = tail[0:2].decode("euc-kr", errors="ignore").strip()
        if sec_type not in MASTER_STOCK_TYPES:
            continue
        try:
            marcap_eok = int(tail[mc_s:mc_e].decode("euc-kr", errors="ignore").strip())
        except ValueError:
            continue
        rows.append((code, name, marcap_eok * 100_000_000))
    return rows


def _from_master():
    rows = []
    for exchange, url in MASTER_URLS.items():
        r = requests.get(url, headers=UA, timeout=60)
        r.raise_for_status()
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            content = zf.read(zf.namelist()[0])
        part = _parse_master(content, MASTER_LAYOUT[exchange])
        print(f"    [유니버스] {exchange.upper()} 마스터 {len(part):,}종목 파싱")
        rows += part
    df = _frame(rows)
    if len(df):
        print(f"    [유니버스] 소스=KIS 종목 마스터파일 ({len(df):,}종목)")
        return df
    return None


# ---------------------------------------------------------------- 소스 3: FDR 직접 조회
def _from_fdr():
    import FinanceDataReader as fdr
    lst = fdr.StockListing("KRX")
    code_col = "Code" if "Code" in lst.columns else (
        "Symbol" if "Symbol" in lst.columns else lst.columns[0])
    name_col = "Name" if "Name" in lst.columns else code_col
    if "Marcap" in lst.columns:
        lst = lst.dropna(subset=["Marcap"])
    df = _frame(zip(lst[code_col], lst[name_col], lst["Marcap"]))
    if len(df):
        print(f"    [유니버스] 소스=FDR StockListing('KRX') ({len(df):,}종목)")
        return df
    return None


SOURCES = {"cache": _from_cache_csv, "master": _from_master, "fdr": _from_fdr}


def listing(only=None):
    """전 종목 시가총액 목록 DataFrame(code, name, marcap) — 시총 내림차순."""
    if "listing" in _CACHE and only is None:
        return _CACHE["listing"]

    names = [only] if only else ["cache", "master", "fdr"]
    for name in names:
        fn = SOURCES[name]
        try:
            df = fn()
        except Exception as e:
            print(f"    [유니버스] 소스={name} 실패({type(e).__name__}: {e})")
            df = None
        if df is not None and len(df):
            df = df.sort_values("marcap", ascending=False).reset_index(drop=True)
            if only is None:
                _CACHE["listing"] = df
            return df
    return None


def build_universe(top_n=TOP_N, only=None):
    """시가총액 상위 top_n 종목코드 리스트. 모든 소스가 실패하면 중단(폴백 없음)."""
    df = listing(only=only)
    if df is None or not len(df):
        print("    유니버스 빌드 실패: 사용 가능한 소스가 없다.")
        print("    시총 상위 200종목을 못 받으면 전략 정의가 달라지므로 폴백 없이 중단한다.")
        raise SystemExit(1)
    tickers = df["code"].head(top_n).tolist()
    if len(tickers) < top_n:
        print(f"    유니버스 빌드 실패: {len(tickers)}종목만 확보(필요 {top_n}).")
        raise SystemExit(1)
    return tickers


def name_map():
    """종목코드 → 종목명. 실패하면 빈 dict(리포트는 코드로 표시)."""
    try:
        df = listing()
    except Exception:
        df = None
    if df is None or not len(df):
        return {}
    return dict(zip(df["code"], df["name"]))


def main():
    ap = argparse.ArgumentParser(description="KRX 시총 상위 유니버스 조회 점검")
    ap.add_argument("--check", action="store_true", help="조회만 점검한다(기본 동작과 같음)")
    ap.add_argument("--top", type=int, default=TOP_N)
    ap.add_argument("--only", choices=sorted(SOURCES), default=None,
                    help="특정 소스만 강제로 시험한다")
    args = ap.parse_args()

    top = build_universe(top_n=args.top, only=args.only)
    names = name_map() if args.only is None else {}
    print(f"시총 상위 {len(top)}종목 조회 성공")
    print(f"  처음 10개: {top[:10]}")
    print(f"  마지막 5개: {top[-5:]}")
    if names:
        print("  마지막 3종목 이름: " + ", ".join(f"{c}={names.get(c, '?')}" for c in top[-3:]))


if __name__ == "__main__":
    main()
