"""Arayüzün Streamlit'ten bağımsız parçaları: tarih aralığı, özet metrikler, Plotly şekilleri.

Mum grafiği düzeltilmemiş OHLC ile çizilir (borsadaki gibi); çizgi grafik ve karşılaştırma `adj_close` (yoksa
`close`) kullanır, böylece temettü/bölünme sonrası getiriler doğru görünür.

Gün 19: gösterge katmanları (SMA/EMA, RSI paneli), korelasyon ısı haritası, canlı akış ve sağlık paneli yardımcıları.
Göstergeler `adj_close` üzerinden hesaplanır (`mart_indicators`); mum grafiğinde (düzeltilmemiş fiyat) aynı günün
`close / adj_close` oranıyla ölçeklenir, böylece temettü sonrası eski mumlarla hizalı kalır.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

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
# Gösterge katmanları: etiket → (mart_indicators sütunu, renk, çizgi tipi)
OVERLAYS: dict[str, tuple[str, str, str]] = {
    "SMA 20": ("sma_20", "#f59e0b", "solid"),
    "SMA 50": ("sma_50", "#8b5cf6", "solid"),
    "SMA 200": ("sma_200", "#0f172a", "solid"),
    "EMA 12": ("ema_12", "#06b6d4", "dot"),
    "EMA 26": ("ema_26", "#ec4899", "dot"),
}
DEFAULT_OVERLAYS = ("SMA 20", "SMA 50")
RSI_LOW, RSI_HIGH = 30, 70
LOCAL_TZ = "Europe/Istanbul"
STREAM_LIVE_S, STREAM_STALE_S = 180, 3600  # akış: <3 dk canlı, <1 sa gecikmeli, üstü durgun
STATUS_BADGES = {"ok": ("🟢", "Sağlıklı"), "warn": ("🟡", "Uyarı var"), "error": ("🔴", "Hata var")}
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


def _layout(fig: go.Figure, title: str, y_title: str, height: int, weekend_breaks: bool = True) -> go.Figure:
    fig.update_layout(
        title=title, height=height, hovermode="x unified", margin={"l": 10, "r": 10, "t": 50, "b": 10},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "xanchor": "right", "x": 1},
    )
    fig.update_yaxes(title_text=y_title, row=1, col=1)
    if weekend_breaks:  # hafta sonları grafikte boşluk bırakmasın (günlük kaynaklarımız hafta sonu kapalı)
        fig.update_xaxes(rangebreaks=[{"bounds": ["sat", "mon"]}])
    return fig


def panel_rows(with_volume: bool, with_rsi: bool = False) -> dict[str, int]:
    """Alt panellerin satır numaraları: fiyat her zaman 1; hacim ve RSI varsa sırayla altına."""
    rows = {"price": 1}
    if with_volume:
        rows["volume"] = len(rows) + 1
    if with_rsi:
        rows["rsi"] = len(rows) + 1
    return rows


def _base_figure(with_volume: bool, with_rsi: bool = False) -> go.Figure:
    n = len(panel_rows(with_volume, with_rsi))
    if n == 1:
        return make_subplots(rows=1, cols=1)
    heights = {2: [0.75, 0.25], 3: [0.6, 0.18, 0.22]}[n]
    return make_subplots(rows=n, cols=1, shared_xaxes=True, row_heights=heights, vertical_spacing=0.03)


def align_indicators(prices: pd.DataFrame, indicators: pd.DataFrame | None, unadjusted: bool) -> pd.DataFrame:
    """Göstergeleri fiyat tarihlerine hizalar (sol birleşim, fiyatta olmayan gün atılır).

    `unadjusted=True` (mum grafiği): SMA/EMA değerleri aynı günün `close / adj_close` oranıyla düzeltilmemiş
    fiyat ölçeğine çevrilir. Oran yoksa (ör. döviz, `adj_close` boş) değerler olduğu gibi kalır. RSI ölçeksizdir.
    """
    cols = [c for c, _, _ in OVERLAYS.values()] + ["rsi_14"]
    if indicators is None or indicators.empty:
        return pd.DataFrame({"price_date": prices["price_date"], **{c: float("nan") for c in cols}})
    ind = indicators[["price_date", *[c for c in cols if c in indicators]]]
    out = prices.reindex(columns=["price_date", "close", "adj_close"]).merge(ind, on="price_date", how="left")
    for c in cols:
        if c not in out:
            out[c] = float("nan")
    if unadjusted:
        ratio = (out["close"] / out["adj_close"]).where(out["adj_close"] > 0).fillna(1.0)
        for c, _, _ in OVERLAYS.values():
            out[c] = out[c] * ratio
    return out[["price_date", *cols]]


def _add_overlays(fig: go.Figure, ind: pd.DataFrame, overlays: tuple[str, ...] | list[str]) -> None:
    for label in overlays:
        col, color, dash = OVERLAYS[label]
        s = ind.dropna(subset=[col])
        if s.empty:  # ör. SMA 200 için yeterli geçmiş yok
            continue
        fig.add_trace(go.Scatter(x=s["price_date"], y=s[col], mode="lines", name=label,
                                 line={"color": color, "width": 1.4, "dash": dash}), row=1, col=1)


def _add_rsi(fig: go.Figure, ind: pd.DataFrame, row: int) -> None:
    s = ind.dropna(subset=["rsi_14"])
    fig.add_trace(go.Scatter(x=s["price_date"], y=s["rsi_14"], mode="lines", name="RSI 14",
                             line={"color": "#7c3aed", "width": 1.5}), row=row, col=1)
    for level, color in ((RSI_HIGH, DOWN_COLOR), (RSI_LOW, UP_COLOR)):  # aşırı alım / aşırı satım
        fig.add_hline(y=level, line_dash="dash", line_color=color, opacity=0.6, row=row, col=1)
    fig.update_yaxes(title_text="RSI", range=[0, 100], tickvals=[0, RSI_LOW, 50, RSI_HIGH, 100], row=row, col=1)


def _add_indicator_layers(fig: go.Figure, prices: pd.DataFrame, indicators: pd.DataFrame | None,
                          overlays, show_rsi: bool, rows: dict[str, int], unadjusted: bool) -> None:
    if indicators is None or (not overlays and not show_rsi):
        return
    ind = align_indicators(prices, indicators, unadjusted)
    _add_overlays(fig, ind, overlays)
    if show_rsi and "rsi" in rows:
        _add_rsi(fig, ind, rows["rsi"])


def _add_volume(fig: go.Figure, df: pd.DataFrame, row: int = 2) -> None:
    up = (df["close"] >= df["open"]) | df["open"].isna()
    colors = [UP_COLOR if u else DOWN_COLOR for u in up]
    fig.add_trace(go.Bar(x=df["price_date"], y=df["volume"], name="Hacim", marker_color=colors, opacity=0.6,
                         showlegend=False), row=row, col=1)
    fig.update_yaxes(title_text="Hacim", row=row, col=1)


def _show_rsi(indicators: pd.DataFrame | None, show_rsi: bool) -> bool:
    return bool(show_rsi and indicators is not None and "rsi_14" in indicators and indicators["rsi_14"].notna().any())


def candlestick_figure(df: pd.DataFrame, title: str, currency: str = "", height: int = 560,
                       indicators: pd.DataFrame | None = None, overlays=(), show_rsi: bool = False) -> go.Figure:
    """Mum grafiği (+ hacim, + RSI alt paneli). OHLC'si eksik satırlar mumdan çıkarılır.

    `indicators` (`ApiClient.indicators()`), `overlays` (`OVERLAYS` etiketleri) ve `show_rsi` gösterge katmanlarını
    açar; göstergeler düzeltilmemiş fiyat ölçeğine çevrilir (bkz. `align_indicators`).
    """
    candles = df.dropna(subset=["open", "high", "low", "close"])
    vol = has_volume(candles)
    rsi = _show_rsi(indicators, show_rsi)
    rows = panel_rows(vol, rsi)
    fig = _base_figure(vol, rsi)
    if rsi:
        height += 140
    fig.add_trace(go.Candlestick(
        x=candles["price_date"], open=candles["open"], high=candles["high"], low=candles["low"],
        close=candles["close"], name=title, increasing_line_color=UP_COLOR, decreasing_line_color=DOWN_COLOR,
    ), row=1, col=1)
    if vol:
        _add_volume(fig, candles, rows["volume"])
    _add_indicator_layers(fig, candles, indicators, overlays, rsi, rows, unadjusted=True)
    fig.update_layout(xaxis_rangeslider_visible=False)
    return _layout(fig, title, currency, height)


def line_figure(df: pd.DataFrame, title: str, currency: str = "", height: int = 560,
                indicators: pd.DataFrame | None = None, overlays=(), show_rsi: bool = False) -> go.Figure:
    """Kapanış çizgisi (`adj_close` öncelikli) + hacim / RSI alt panelleri ve gösterge katmanları."""
    col = value_column(df)
    s = df.dropna(subset=[col])
    vol = has_volume(s)
    rsi = _show_rsi(indicators, show_rsi)
    rows = panel_rows(vol, rsi)
    fig = _base_figure(vol, rsi)
    if rsi:
        height += 140
    label = "Düzeltilmiş kapanış" if col == "adj_close" else "Kapanış"
    fig.add_trace(go.Scatter(x=s["price_date"], y=s[col], mode="lines", name=label,
                             line={"color": LINE_COLORS[0], "width": 2}), row=1, col=1)
    if vol:
        _add_volume(fig, s, rows["volume"])
    # Çizgi `adj_close` ise göstergeler zaten aynı ölçekte; yalnızca `close` çiziliyorsa (adj yok) oran 1 olur
    _add_indicator_layers(fig, s, indicators, overlays, rsi, rows, unadjusted=(col == "close"))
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


# --- Korelasyon ısı haritası --------------------------------------------------------------------------------

ASSET_ORDER = {"fx": 0, "gold": 1, "index": 2, "stock": 3}


def correlation_matrix(corr: pd.DataFrame) -> pd.DataFrame:
    """`/correlations` çiftlerinden (a < b, tek yön) simetrik kare matris; köşegen 1.

    Sıra: döviz, altın, endeks, hisse (aynı sınıf içinde alfabetik), böylece bloklar ısı haritasında yan yana.
    """
    pairs = corr.dropna(subset=["correlation"])
    if pairs.empty:
        return pd.DataFrame(dtype=float)
    classes = {**dict(zip(pairs["instrument_a"], pairs["asset_class_a"], strict=True)),
               **dict(zip(pairs["instrument_b"], pairs["asset_class_b"], strict=True))}
    codes = sorted(classes, key=lambda c: (ASSET_ORDER.get(classes[c], 9), c))
    m = pd.DataFrame(float("nan"), index=codes, columns=codes)
    for a, b, v in pairs[["instrument_a", "instrument_b", "correlation"]].itertuples(index=False):
        m.loc[a, b] = m.loc[b, a] = float(v)
    for c in codes:
        m.loc[c, c] = 1.0
    return m


def heatmap_figure(matrix: pd.DataFrame, title: str, height: int = 620) -> go.Figure:
    """-1..1 ölçekli kırmızı-mavi ısı haritası; hücrelerde iki ondalıklı değer."""
    text = matrix.map(lambda v: "" if pd.isna(v) else f"{v:.2f}")
    fig = go.Figure(go.Heatmap(
        z=matrix.values, x=list(matrix.columns), y=list(matrix.index), zmin=-1, zmax=1, zmid=0,
        colorscale="RdBu", text=text.values, texttemplate="%{text}", hoverongaps=False,
        hovertemplate="%{y} × %{x}<br>korelasyon: %{z:.3f}<extra></extra>", colorbar={"title": "ρ"},
    ))
    fig.update_layout(title=title, height=height, margin={"l": 10, "r": 10, "t": 50, "b": 10})
    fig.update_yaxes(autorange="reversed")  # köşegen sol üstten sağ alta
    return fig


def strongest_pairs(corr: pd.DataFrame, n: int = 5) -> pd.DataFrame:
    """Mutlak değerce en güçlü n çift (en yüksek pozitif ve en negatif ilişkiler)."""
    pairs = corr.dropna(subset=["correlation"])
    order = pairs["correlation"].abs().sort_values(ascending=False).index
    return pairs.loc[order, ["instrument_a", "instrument_b", "correlation"]].head(n).reset_index(drop=True)


# --- Canlı akış paneli --------------------------------------------------------------------------------------


def stream_state(lag_seconds: float | None) -> tuple[str, str]:
    """Akış gecikmesinden (son fiyatın yaşı) durum: canlı / gecikmeli / durgun / yok."""
    if lag_seconds is None:
        return "⚪", "akış verisi yok"
    if lag_seconds < STREAM_LIVE_S:
        return "🟢", "canlı"
    if lag_seconds < STREAM_STALE_S:
        return "🟡", "gecikmeli"
    return "🔴", "durgun"


def live_table(latest: pd.DataFrame, now: datetime) -> pd.DataFrame:
    """Canlı panel tablosu: son fiyat, 5/15 dk ortalamalar, ortalamadan sapma (%) ve fiyatın yaşı (dk)."""
    cols = ["symbol", "kind", "price", "currency", "ma_5m", "ma_15m", "vs_ma_15m", "age_min", "source", "ts"]
    if latest.empty:
        return pd.DataFrame(columns=cols)
    out = latest.copy()
    out["vs_ma_15m"] = (out["price"] / out["ma_15m"] - 1).where(out["ma_15m"] > 0)
    out["age_min"] = ((pd.Timestamp(now) - out["ts"]).dt.total_seconds() / 60).round(1)
    out["ts"] = out["ts"].dt.tz_convert(LOCAL_TZ)
    order = out["kind"].map(ASSET_ORDER).fillna(9)
    return out.assign(_o=order).sort_values(["_o", "symbol", "source"])[cols].reset_index(drop=True)


def intraday_figure(df: pd.DataFrame, title: str, currency: str = "", height: int = 420) -> go.Figure:
    """Dakikalık fiyat + 5/15 dk zaman pencereli ortalamalar (yerel saat, hafta sonu kırpması yok)."""
    fig = make_subplots(rows=1, cols=1)
    x = df["ts"].dt.tz_convert(LOCAL_TZ)
    for col, name, color, width in (("price", "Fiyat", LINE_COLORS[0], 2), ("ma_5m", "Ort. 5 dk", "#f59e0b", 1.4),
                                    ("ma_15m", "Ort. 15 dk", "#8b5cf6", 1.4)):
        fig.add_trace(go.Scatter(x=x, y=df[col], mode="lines", name=name, line={"color": color, "width": width}),
                      row=1, col=1)
    return _layout(fig, title, currency, height, weekend_breaks=False)


# --- Pipeline sağlık paneli ---------------------------------------------------------------------------------


def health_badge(status: str | None) -> tuple[str, str]:
    return STATUS_BADGES.get(status or "", ("⚪", "Bilinmiyor"))


def problems_frame(health: dict) -> pd.DataFrame:
    rows = health.get("problems") or []
    df = pd.DataFrame(rows, columns=["severity", "kind", "subject", "detail"])
    df.insert(0, "", df["severity"].map({"error": "🔴", "warn": "🟡"}).fillna("⚪"))
    return df


def runs_frame(health: dict) -> pd.DataFrame:
    cols = ["source", "status", "run_trigger", "started_at", "finished_at", "duration_s", "rows_loaded", "error"]
    df = pd.DataFrame(health.get("last_runs") or [])
    if df.empty:
        return pd.DataFrame(columns=cols)
    for c in ("started_at", "finished_at"):
        df[c] = pd.to_datetime(df[c], utc=True, errors="coerce")
    df["duration_s"] = (df["finished_at"] - df["started_at"]).dt.total_seconds().round(1)
    for c in ("started_at", "finished_at"):
        df[c] = df[c].dt.tz_convert(LOCAL_TZ)
    icons = {"success": "✅", "failed": "❌", "running": "⏳"}
    df["status"] = df["status"].map(lambda v: f"{icons.get(v, '•')} {v}")
    return df.reindex(columns=cols)


def alerts_frame(health: dict) -> pd.DataFrame:
    cols = ["sent_at", "severity", "kind", "title", "channels"]
    df = pd.DataFrame(health.get("recent_alerts") or [], columns=cols)
    df["sent_at"] = pd.to_datetime(df["sent_at"], utc=True, errors="coerce").dt.tz_convert(LOCAL_TZ)
    df["channels"] = df["channels"].map(lambda c: ", ".join(c) if isinstance(c, list) and c else "gönderilemedi")
    return df
