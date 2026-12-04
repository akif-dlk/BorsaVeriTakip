"""BorsaVeriTakip Streamlit arayüzü (Gün 18): döviz / altın / hisse sekmeleri, mum ve çizgi grafikler.

Veriyi yalnızca REST API'den (`BVT_API_URL`, varsayılan http://localhost:8000) alır; veritabanına bağlanmaz.
Çalıştırma:
    PYTHONPATH=src streamlit run src/bvt/dashboard/app.py
    docker compose --profile ui up -d --build     # http://localhost:8501
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pandas as pd
import streamlit as st

try:
    import bvt  # noqa: F401
except ImportError:  # `streamlit run` PYTHONPATH olmadan çağrıldıysa src/ dizinini ekle
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bvt.dashboard import charts  # noqa: E402
from bvt.dashboard.client import ApiClient, ApiError, api_url  # noqa: E402

CACHE_TTL = 300  # sn; günlük veri olduğu için 5 dk yeterince taze
CUSTOM = "Özel"

st.set_page_config(page_title="BorsaVeriTakip", page_icon="📈", layout="wide")


# --- Önbellekli API çağrıları (adres anahtarın parçası: farklı API'ler karışmaz) ------------------------------

@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def load_instruments(base_url: str) -> pd.DataFrame:
    return ApiClient(base_url).instruments()


@st.cache_data(ttl=CACHE_TTL, show_spinner="Fiyatlar yükleniyor…")
def load_prices(base_url: str, code: str, start: date | None, end: date | None) -> pd.DataFrame:
    return ApiClient(base_url).prices(code, start=start, end=end)


@st.cache_data(ttl=30, show_spinner=False)
def api_healthy(base_url: str) -> bool:
    return ApiClient(base_url, attempts=1, timeout=3).health()


# --- Bileşenler ---------------------------------------------------------------------------------------------

def _pct(x: float | None) -> str | None:
    return None if x is None else f"{x:+.2%}"


def _num(x: float) -> str:
    return f"{x:,.4f}" if abs(x) < 10 else f"{x:,.2f}"


def date_range_picker(key: str, first: date | None, last: date | None) -> tuple[date | None, date | None]:
    options = [*charts.RANGE_PRESETS, CUSTOM]
    preset = st.segmented_control("Aralık", options, default=charts.DEFAULT_PRESET, key=f"{key}_preset",
                                  help="A = ay, Y = yıl, YB = yılbaşından beri") or charts.DEFAULT_PRESET
    today = last or date.today()  # son veri gününe göre: hafta sonu/tatilde boş grafik olmasın
    if preset != CUSTOM:
        return charts.resolve_range(preset, today)
    default_start, _ = charts.resolve_range(charts.DEFAULT_PRESET, today)
    picked = st.date_input("Tarih aralığı", value=(max(default_start, first) if first else default_start, today),
                           min_value=first, max_value=today, key=f"{key}_dates", format="DD.MM.YYYY")
    if isinstance(picked, tuple | list):
        if len(picked) == 2:
            return picked[0], picked[1]
        if len(picked) == 1:  # kullanıcı yalnızca başlangıcı seçti
            return picked[0], today
    return None, today


def summary_metrics(df: pd.DataFrame, currency: str) -> None:
    s = charts.summarize(df)
    if s is None:
        return
    unit = f" · {currency}" if currency else ""
    cols = st.columns(5)
    cols[0].metric(f"Son{unit} ({s.last_date:%d.%m.%Y})", _num(s.last), _pct(s.day_change))
    cols[1].metric("Dönem getirisi", _pct(s.period_return) or "–")
    cols[2].metric("Dönem yükseği", _num(s.high))
    cols[3].metric("Dönem düşüğü", _num(s.low))
    cols[4].metric("İşlem günü", f"{s.days}")


def comparison(key: str, base_url: str, code: str, all_instruments: pd.DataFrame, start: date | None,
               end: date | None) -> None:
    with st.expander("Diğer enstrümanlarla karşılaştır (ilk ortak gün = 100)"):
        others = [c for c in all_instruments["instrument_code"] if c != code]
        picked = st.multiselect("Enstrümanlar", others, key=f"{key}_compare", max_selections=7,
                                placeholder="ör. USDTRY, XAUTRY_GRAM, XU100")
        if not picked:
            st.caption("Seçilen enstrümanlar aynı tarih aralığında, getiri bazında (düzeltilmiş kapanış) "
                       "karşılaştırılır. Takvimler farklıysa ortak ilk günden başlanır.")
            return
        frames = {}
        for c in [code, *picked]:
            try:
                frames[c] = load_prices(base_url, c, start, end)
            except ApiError as exc:
                st.warning(f"{c}: {exc}")
        norm = charts.normalize(frames)
        if norm.empty:
            st.info("Karşılaştırılacak ortak veri yok.")
            return
        st.plotly_chart(charts.comparison_figure(norm), key=f"{key}_compare_chart")


def instrument_tab(key: str, base_url: str, instruments: pd.DataFrame, all_instruments: pd.DataFrame) -> None:
    if instruments.empty:
        st.info("Bu sekmede gösterilecek enstrüman yok. Önce veri çekip `dbt build` çalıştırın.")
        return
    names = dict(zip(instruments["instrument_code"], instruments["instrument_name"].fillna(""), strict=True))
    left, mid, right = st.columns([2, 4, 2])
    with left:
        code = st.selectbox("Enstrüman", list(names), key=f"{key}_instrument",
                            format_func=lambda c: f"{c} · {names[c]}" if names[c] else c)
    row = instruments.set_index("instrument_code").loc[code]
    first = row["first_price_date"] if pd.notna(row["first_price_date"]) else None
    last = row["last_price_date"] if pd.notna(row["last_price_date"]) else None
    with mid:
        start, end = date_range_picker(key, first, last)
    with right:
        kind = st.segmented_control("Grafik", ["Mum", "Çizgi"], default="Mum", key=f"{key}_kind") or "Mum"

    try:
        df = load_prices(base_url, code, start, end)
    except ApiError as exc:
        st.error(f"Fiyatlar alınamadı: {exc}")
        return
    if df.empty:
        st.info("Seçilen aralıkta veri yok.")
        return

    currency = str(row["currency"] or "")
    title = f"{code} · {names[code]}" if names[code] else code
    summary_metrics(df, currency)
    if kind == "Mum" and not charts.has_ohlc(df):
        st.caption("Bu enstrüman için açılış/yüksek/düşük verisi yok; çizgi grafik gösteriliyor.")
        kind = "Çizgi"
    fig = (charts.candlestick_figure if kind == "Mum" else charts.line_figure)(df, title, currency)
    st.plotly_chart(fig, key=f"{key}_chart")

    comparison(key, base_url, code, all_instruments, start, end)
    with st.expander("Veri tablosu"):
        st.dataframe(df.sort_values("price_date", ascending=False), hide_index=True,
                     column_config={"price_date": st.column_config.DateColumn("Tarih", format="DD.MM.YYYY")})
        st.download_button("CSV indir", df.to_csv(index=False).encode("utf-8"), file_name=f"{code}.csv",
                           mime="text/csv", key=f"{key}_csv")


# --- Sayfa --------------------------------------------------------------------------------------------------

def main() -> None:
    base_url = api_url()
    with st.sidebar:
        st.header("BorsaVeriTakip")
        healthy = api_healthy(base_url)
        st.markdown(f"API: `{base_url}` {'🟢' if healthy else '🔴'}")
        if st.button("Verileri yenile", help="Önbelleği temizler (veri 5 dk önbellekte tutulur)"):
            st.cache_data.clear()
            st.rerun()
        st.caption("Kaynak: Yahoo Finance (yfinance), opsiyonel TCMB EVDS. Gram altın = ons × USDTRY / 31.1034768.")
        st.caption("Veriler yalnızca eğitim amaçlıdır, yatırım tavsiyesi değildir.")

    st.title("📈 Döviz, altın ve BIST")
    try:
        instruments = load_instruments(base_url)
    except ApiError as exc:
        st.error(f"Enstrüman listesi alınamadı: {exc}")
        st.caption("API'nin çalıştığından emin olun: `docker compose --profile api up -d api` "
                   "ya da `PYTHONPATH=src uvicorn bvt.api:app`.")
        return

    tabs = st.tabs(list(charts.TABS))
    for tab, classes in zip(tabs, charts.TABS.values(), strict=True):
        with tab:
            subset = instruments[instruments["asset_class"].isin(classes)].reset_index(drop=True)
            instrument_tab(classes[0], base_url, subset, instruments)


main()
