"""Arayüzün Streamlit'ten bağımsız parçaları: tarih aralığı, özet metrikler, Plotly şekilleri.

Mum grafiği düzeltilmemiş OHLC ile çizilir (borsadaki gibi); çizgi grafik ve karşılaştırma `adj_close` (yoksa
`close`) kullanır, böylece temettü/bölünme sonrası getiriler doğru görünür.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

# Sekmeler → API varlık sınıfları. Hisse sekmesi BIST 100 endeksini de gösterir.
TABS: dict[str, tuple[str, ...]] = {"Döviz": ("fx",), "Altın": ("gold",), "Hisse": ("stock", "index")}

RANGE_PRESETS: dict[str, int | None] = {
    "1A": 31, "3A": 92, "6A": 183, "YB": None, "1Y": 365, "3Y": 3 * 365, "5Y": 5 * 365, "Tümü": None,
}
DEFAULT_PRESET = "1Y"

UP_COLOR, DOWN_COLOR = "#16a34a", "#dc2626"
LINE_COLORS = ["#2563eb", "#ea580c", "#16a34a", "#9333ea", "#0891b2", "#db2777", "#65a30d", "#ca8a04"]


def resolve_range(preset: str, today: date) -> tuple[date | None, date]:
    """Ön ayar → (başlangıç, bitiş). "Tümü" başlangıç vermez; "YB" yılbaşından bugüne."""
    if preset not in RANGE_PRESETS:
        raise ValueError(f"Bilinmeyen aralık: {preset}")
    if preset == "YB":
        return date(today.year, 1, 1), today
    days = RANGE_PRESETS[preset]
    return (today - timedelta(days=days) if days else None), today


def value_column(df: pd.DataFrame) -> str:
    """Çizgi/getiri için kullanılacak sütun: `adj_close` doluysa o, değilse `close`."""
    return "adj_close" if "adj_close" in df and df["adj_close"].notna().any() else "close"


def has_ohlc(df: pd.DataFrame) -> bool:
    """Mum grafiği çizilebilir mi? (en az bir satırda açılış/yüksek/düşük/kapanış dolu)"""
    cols = ["open", "high", "low", "close"]
    return not df.empty and all(c in df for c in cols) and bool(df[cols].notna().all(axis=1).any())


def has_volume(df: pd.DataFrame) -> bool:
    return "volume" in df and bool((df["volume"].fillna(0) > 0).any())


@dataclass(frozen=True)
class Summary:
    last_date: date
    last: float
    day_change: float | None      # son iki işlem günü arası basit getiri
    period_return: float | None   # aralığın ilk ve son değeri arası basit getiri
    high: float
    low: float
    days: int


def summarize(df: pd.DataFrame) -> Summary | None:
    """Seçili aralığın özet metrikleri (değer sütunu üzerinden); veri yoksa None."""
    if df.empty:
        return None
    col = value_column(df)
    s = df.dropna(subset=[col])
    if s.empty:
        return None
    values = s[col].astype(float)
    first, last = values.iloc[0], values.iloc[-1]
    prev = values.iloc[-2] if len(values) > 1 else None
    high = s["high"].max() if "high" in s and s["high"].notna().any() else values.max()
    low = s["low"].min() if "low" in s and s["low"].notna().any() else values.min()
    return Summary(
        last_date=pd.Timestamp(s["price_date"].iloc[-1]).date(),
        last=float(last),
        day_change=float(last / prev - 1) if prev else None,
        period_return=float(last / first - 1) if len(values) > 1 and first else None,
        high=float(high),
        low=float(low),
        days=len(values),
    )


def normalize(frames: dict[str, pd.DataFrame]) -> pd.DataFrame:
    """Birden çok enstrümanı ortak ilk günde 100'e eşitler (uzun biçim: price_date, instrument_code, value).

    Takvimler farklı olabilir (BIST tatili, ABD vadeli altın): seriler, hepsinin verisi olan ilk günden
    (ortak başlangıç) itibaren kesilir ve her biri o gündeki ya da sonraki ilk kendi değerine bölünür.
    """
    parts = []
    for code, df in frames.items():
        if df.empty:
            continue
        col = value_column(df)
        s = df[["price_date", col]].dropna().rename(columns={col: "raw"})
        if not s.empty:
            parts.append(s.assign(instrument_code=code))
    if not parts:
        return pd.DataFrame(columns=["price_date", "instrument_code", "value"])
    common_start = max(p["price_date"].min() for p in parts)
    out = []
    for p in parts:
        q = p[p["price_date"] >= common_start]
        if q.empty:  # bu seri ortak başlangıçtan önce bitiyor: karşılaştırılamaz
            continue
        out.append(q.assign(value=q["raw"] / q["raw"].iloc[0] * 100.0))
    if not out:
        return pd.DataFrame(columns=["price_date", "instrument_code", "value"])
    return pd.concat(out, ignore_index=True)[["price_date", "instrument_code", "value"]]


def _layout(fig: go.Figure, title: str, y_title: str, height: int) -> go.Figure:
    fig.update_layout(
        title=title, height=height, hovermode="x unified", margin={"l": 10, "r": 10, "t": 50, "b": 10},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "xanchor": "right", "x": 1},
    )
    fig.update_yaxes(title_text=y_title, row=1, col=1)
    # Hafta sonları grafikte boşluk bırakmasın (tüm kaynaklarımız hafta sonu kapalı)
    fig.update_xaxes(rangebreaks=[{"bounds": ["sat", "mon"]}])
    return fig


def _base_figure(with_volume: bool) -> go.Figure:
    if with_volume:
        return make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.75, 0.25], vertical_spacing=0.03)
    return make_subplots(rows=1, cols=1)


def _add_volume(fig: go.Figure, df: pd.DataFrame) -> None:
    up = (df["close"] >= df["open"]) | df["open"].isna()
    colors = [UP_COLOR if u else DOWN_COLOR for u in up]
    fig.add_trace(go.Bar(x=df["price_date"], y=df["volume"], name="Hacim", marker_color=colors, opacity=0.6,
                         showlegend=False), row=2, col=1)
    fig.update_yaxes(title_text="Hacim", row=2, col=1)


def candlestick_figure(df: pd.DataFrame, title: str, currency: str = "", height: int = 560) -> go.Figure:
    """Mum grafiği (+ hacim varsa alt panel). OHLC'si eksik satırlar mumdan çıkarılır."""
    candles = df.dropna(subset=["open", "high", "low", "close"])
    vol = has_volume(candles)
    fig = _base_figure(vol)
    fig.add_trace(go.Candlestick(
        x=candles["price_date"], open=candles["open"], high=candles["high"], low=candles["low"],
        close=candles["close"], name=title, increasing_line_color=UP_COLOR, decreasing_line_color=DOWN_COLOR,
    ), row=1, col=1)
    if vol:
        _add_volume(fig, candles)
    fig.update_layout(xaxis_rangeslider_visible=False)
    return _layout(fig, title, currency, height)


def line_figure(df: pd.DataFrame, title: str, currency: str = "", height: int = 560) -> go.Figure:
    """Kapanış çizgisi (`adj_close` öncelikli) + hacim varsa alt panel."""
    col = value_column(df)
    s = df.dropna(subset=[col])
    vol = has_volume(s)
    fig = _base_figure(vol)
    label = "Düzeltilmiş kapanış" if col == "adj_close" else "Kapanış"
    fig.add_trace(go.Scatter(x=s["price_date"], y=s[col], mode="lines", name=label,
                             line={"color": LINE_COLORS[0], "width": 2}), row=1, col=1)
    if vol:
        _add_volume(fig, s)
    return _layout(fig, title, currency, height)


def comparison_figure(norm: pd.DataFrame, title: str = "Karşılaştırma (ilk gün = 100)",
                      height: int = 480) -> go.Figure:
    """`normalize()` çıktısından çok serili çizgi grafik."""
    fig = make_subplots(rows=1, cols=1)
    for i, (code, g) in enumerate(norm.groupby("instrument_code", sort=False)):
        fig.add_trace(go.Scatter(x=g["price_date"], y=g["value"], mode="lines", name=str(code),
                                 line={"color": LINE_COLORS[i % len(LINE_COLORS)], "width": 2}), row=1, col=1)
    fig.add_hline(y=100, line_dash="dot", line_color="gray", opacity=0.6)
    return _layout(fig, title, "Endeks (100)", height)
