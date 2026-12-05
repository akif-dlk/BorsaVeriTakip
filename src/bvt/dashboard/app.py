"""BorsaVeriTakip Streamlit arayüzü.

Gün 18: döviz / altın / hisse sekmeleri, mum ve çizgi grafikler, karşılaştırma.
Gün 19: SMA/EMA katmanları ve RSI paneli, korelasyon ısı haritası, canlı akış paneli (otomatik yenilenir),
pipeline sağlık durumu (bayat veri, dbt testleri, son çalışmalar, alarm geçmişi).

Veriyi yalnızca REST API'den (`BVT_API_URL`, varsayılan http://localhost:8000) alır; veritabanına bağlanmaz.
Çalıştırma:
    PYTHONPATH=src streamlit run src/bvt/dashboard/app.py
    docker compose --profile ui up -d --build     # http://localhost:8501
"""
from __future__ import annotations

import sys
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

try:
    import bvt  # noqa: F401
except ImportError:  # `streamlit run` PYTHONPATH olmadan çağrıldıysa src/ dizinini ekle
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from bvt.dashboard import charts  # noqa: E402
from bvt.dashboard.client import ApiClient, ApiError, api_url  # noqa: E402

CACHE_TTL = 300  # sn; günlük veri olduğu için 5 dk yeterince taze
LIVE_TTL = 30    # sn; akış dakikalık, panel en sık LIVE_REFRESH_S'de bir yenilenir
LIVE_REFRESH_S = 60
CUSTOM = "Özel"
EXTRA_TABS = ("Korelasyon", "Canlı akış", "Sağlık")

st.set_page_config(page_title="BorsaVeriTakip", page_icon="📈", layout="wide")


# --- Önbellekli API çağrıları (adres anahtarın parçası: farklı API'ler karışmaz) ------------------------------

@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def load_instruments(base_url: str) -> pd.DataFrame:
    return ApiClient(base_url).instruments()


@st.cache_data(ttl=CACHE_TTL, show_spinner="Fiyatlar yükleniyor…")
def load_prices(base_url: str, code: str, start: date | None, end: date | None) -> pd.DataFrame:
    return ApiClient(base_url).prices(code, start=start, end=end)


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def load_indicators(base_url: str, code: str, start: date | None, end: date | None) -> pd.DataFrame:
    return ApiClient(base_url).indicators(code, start=start, end=end)


@st.cache_data(ttl=CACHE_TTL, show_spinner="Korelasyonlar yükleniyor…")
def load_correlations(base_url: str, window: int) -> pd.DataFrame:
    return ApiClient(base_url).correlations(window)


@st.cache_data(ttl=LIVE_TTL, show_spinner=False)
def load_intraday_latest(base_url: str) -> pd.DataFrame:
    return ApiClient(base_url, attempts=2).intraday_latest()


@st.cache_data(ttl=LIVE_TTL, show_spinner=False)
def load_intraday(base_url: str, symbol: str, minutes: int, source: str | None) -> pd.DataFrame:
    return ApiClient(base_url, attempts=2).intraday(symbol, minutes=minutes, source=source)


@st.cache_data(ttl=60, show_spinner=False)
def load_pipeline_health(base_url: str) -> dict:
    return ApiClient(base_url, attempts=2).pipeline_health()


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
    ov_col, rsi_col = st.columns([6, 1])
    with ov_col:
        overlays = st.multiselect("Göstergeler", list(charts.OVERLAYS), default=list(charts.DEFAULT_OVERLAYS),
                                  key=f"{key}_overlays", help="Düzeltilmiş kapanış üzerinden hareketli ortalamalar")
    with rsi_col:
        show_rsi = st.toggle("RSI 14", value=True, key=f"{key}_rsi", help=f"Aşırı alım > {charts.RSI_HIGH}, "
                             f"aşırı satım < {charts.RSI_LOW}")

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
    indicators = None
    if overlays or show_rsi:
        try:
            indicators = load_indicators(base_url, code, start, end)
        except ApiError as exc:
            st.warning(f"Göstergeler alınamadı, yalnızca fiyat çiziliyor: {exc}")
    fig = (charts.candlestick_figure if kind == "Mum" else charts.line_figure)(
        df, title, currency, indicators=indicators, overlays=overlays, show_rsi=show_rsi)
    st.plotly_chart(fig, key=f"{key}_chart")
    if indicators is not None and not indicators.empty:
        rsi_caption(indicators)

    comparison(key, base_url, code, all_instruments, start, end)
    with st.expander("Veri tablosu"):
        st.dataframe(df.sort_values("price_date", ascending=False), hide_index=True,
                     column_config={"price_date": st.column_config.DateColumn("Tarih", format="DD.MM.YYYY")})
        st.download_button("CSV indir", df.to_csv(index=False).encode("utf-8"), file_name=f"{code}.csv",
                           mime="text/csv", key=f"{key}_csv")


def rsi_caption(ind: pd.DataFrame) -> None:
    last = ind.dropna(subset=["rsi_14"])
    if last.empty:
        return
    row = last.iloc[-1]
    zone = {"overbought": "aşırı alım", "oversold": "aşırı satım"}.get(str(row["rsi_zone"]), "nötr")
    vol = f" · 20 günlük yıllık volatilite {row['volatility_20d']:.1%}" if pd.notna(row["volatility_20d"]) else ""
    st.caption(f"Son RSI 14: **{row['rsi_14']:.1f}** ({zone}){vol}")


# --- Korelasyon sekmesi -------------------------------------------------------------------------------------

def correlation_tab(base_url: str) -> None:
    left, right = st.columns([2, 5])
    with left:
        window = st.segmented_control("Pencere", [60, 252], default=60, key="corr_window",
                                      format_func=lambda w: f"{w} gün", help="Ortak işlem günü sayısı") or 60
    try:
        corr = load_correlations(base_url, int(window))
    except ApiError as exc:
        st.error(f"Korelasyonlar alınamadı: {exc}")
        return
    matrix = charts.correlation_matrix(corr)
    if matrix.empty:
        st.info("Korelasyon verisi yok (pencere dolacak kadar geçmiş gerekir; `dbt build` çalıştırın).")
        return
    day = corr["price_date"].max()
    with right:
        st.caption(f"Günlük log getirilerin {window} günlük hareketli Pearson korelasyonu · {day:%d.%m.%Y}")
    st.plotly_chart(charts.heatmap_figure(matrix, f"Korelasyon ısı haritası ({window} gün)"), key="corr_heatmap")
    with st.expander("En güçlü ilişkiler"):
        st.dataframe(charts.strongest_pairs(corr, 10), hide_index=True,
                     column_config={"correlation": st.column_config.NumberColumn("Korelasyon", format="%.3f")})


# --- Canlı akış sekmesi -------------------------------------------------------------------------------------

def live_panel(base_url: str) -> None:
    try:
        latest = load_intraday_latest(base_url)
    except ApiError as exc:
        st.error(f"Akış verisi alınamadı: {exc}")
        return
    now = datetime.now(UTC)
    if latest.empty:
        st.info("Henüz akış verisi yok. Akışı başlatın: `docker compose --profile streaming up -d` "
                "(simülasyon için `BVT_STREAM_MODE=simulate`).")
        return
    icon, label = charts.stream_state((now - latest["ts"].max()).total_seconds())
    st.markdown(f"{icon} Akış **{label}** · son fiyat {latest['ts'].max().tz_convert(charts.LOCAL_TZ):%d.%m.%Y %H:%M}"
                f" · güncelleme {now.astimezone(ZoneInfo(charts.LOCAL_TZ)):%H:%M:%S}")
    table = charts.live_table(latest, now)
    st.dataframe(table, hide_index=True, column_config={
        "symbol": "Sembol", "kind": "Tür", "currency": "Birim", "source": "Kaynak",
        "price": st.column_config.NumberColumn("Fiyat", format="%.4f"),
        "ma_5m": st.column_config.NumberColumn("Ort. 5 dk", format="%.4f"),
        "ma_15m": st.column_config.NumberColumn("Ort. 15 dk", format="%.4f"),
        "vs_ma_15m": st.column_config.NumberColumn("15 dk ort. farkı", format="percent"),
        "age_min": st.column_config.NumberColumn("Yaş (dk)", format="%.1f"),
        "ts": st.column_config.DatetimeColumn("Zaman", format="DD.MM HH:mm"),
    })
    symbols = sorted(latest["symbol"].unique())
    c1, c2 = st.columns([3, 2])
    with c1:
        symbol = st.selectbox("Sembol", symbols, key="live_symbol")
    with c2:
        minutes = st.select_slider("Pencere (dk)", [30, 60, 120, 240, 480], value=120, key="live_minutes")
    sources = latest.loc[latest["symbol"] == symbol, "source"].unique()
    source = sources[0] if len(sources) == 1 else None
    try:
        series = load_intraday(base_url, symbol, int(minutes), source)
    except ApiError as exc:
        st.warning(f"{symbol} akışı alınamadı: {exc}")
        return
    if series.empty:
        st.info("Bu pencerede veri yok.")
        return
    currency = str(series["currency"].iloc[-1])
    st.plotly_chart(charts.intraday_figure(series, f"{symbol} · son {minutes} dk", currency), key="live_chart")


def live_tab(base_url: str) -> None:
    auto = st.toggle(f"Otomatik yenile ({LIVE_REFRESH_S} sn)", value=True, key="live_auto")
    # Yalnızca bu bölüm yeniden çalışır (st.fragment); sayfanın geri kalanı yeniden çizilmez
    st.fragment(run_every=LIVE_REFRESH_S if auto else None)(live_panel)(base_url)


# --- Sağlık sekmesi -----------------------------------------------------------------------------------------

def health_tab(base_url: str) -> None:
    try:
        health = load_pipeline_health(base_url)
    except ApiError as exc:
        st.error(f"Sağlık durumu alınamadı: {exc}")
        return
    icon, label = charts.health_badge(health.get("status"))
    problems = charts.problems_frame(health)
    n_err = int((problems["severity"] == "error").sum())
    stream = health.get("stream") or {}
    s_icon, s_label = charts.stream_state(stream.get("lag_seconds"))
    checked = pd.Timestamp(health.get("checked_at")).tz_convert(charts.LOCAL_TZ)
    cols = st.columns(4)
    cols[0].metric("Genel durum", f"{icon} {label}")
    cols[1].metric("Hata / uyarı", f"{n_err} / {len(problems) - n_err}")
    cols[2].metric("Canlı akış", f"{s_icon} {s_label}", f"{stream.get('symbols', 0)} sembol", delta_color="off")
    cols[3].metric("Kontrol", f"{checked:%H:%M}", f"referans {health.get('reference_date')}", delta_color="off")

    st.subheader("Sorunlar")
    if problems.empty:
        st.success("Bayat veri, başarısız dbt testi, eksik gün veya başarısız çalışma yok.")
    else:
        st.dataframe(problems.drop(columns=["severity"]), hide_index=True,
                     column_config={"kind": "Tür", "subject": "Konu", "detail": "Ayrıntı"})
    st.subheader("Kaynak başına son çalışma")
    runs = charts.runs_frame(health)
    if runs.empty:
        st.caption("`ops.pipeline_runs` kaydı yok.")
    else:
        st.dataframe(runs, hide_index=True, column_config={
            "source": "Kaynak", "status": "Durum", "run_trigger": "Tetikleyen", "rows_loaded": "Satır",
            "duration_s": st.column_config.NumberColumn("Süre (sn)", format="%.1f"), "error": "Hata",
            "started_at": st.column_config.DatetimeColumn("Başlangıç", format="DD.MM.YYYY HH:mm"),
            "finished_at": st.column_config.DatetimeColumn("Bitiş", format="DD.MM.YYYY HH:mm"),
        })
    st.subheader("Son alarmlar")
    alerts = charts.alerts_frame(health)
    if alerts.empty:
        st.caption("Gönderilmiş alarm yok.")
    else:
        st.dataframe(alerts, hide_index=True, column_config={
            "sent_at": st.column_config.DatetimeColumn("Zaman", format="DD.MM.YYYY HH:mm"),
            "severity": "Önem", "kind": "Tür", "title": "Başlık", "channels": "Kanallar"})
    st.caption("Kontroller günlük alarm göreviyle (`python -m bvt.alerts`) aynıdır; bu sayfa bildirim göndermez.")


def sidebar_health(base_url: str) -> None:
    try:
        status = load_pipeline_health(base_url).get("status")
    except ApiError:
        return
    icon, label = charts.health_badge(status)
    st.markdown(f"Pipeline: {icon} {label}")


# --- Sayfa --------------------------------------------------------------------------------------------------

def main() -> None:
    base_url = api_url()
    with st.sidebar:
        st.header("BorsaVeriTakip")
        healthy = api_healthy(base_url)
        st.markdown(f"API: `{base_url}` {'🟢' if healthy else '🔴'}")
        if healthy:
            sidebar_health(base_url)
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

    tabs = st.tabs([*charts.TABS, *EXTRA_TABS])
    for tab, classes in zip(tabs, charts.TABS.values(), strict=False):
        with tab:
            subset = instruments[instruments["asset_class"].isin(classes)].reset_index(drop=True)
            instrument_tab(classes[0], base_url, subset, instruments)
    corr_tab, live, health = tabs[len(charts.TABS):]
    with corr_tab:
        correlation_tab(base_url)
    with live:
        live_tab(base_url)
    with health:
        health_tab(base_url)


main()
