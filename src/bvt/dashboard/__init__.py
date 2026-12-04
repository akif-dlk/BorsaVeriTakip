"""Streamlit arayüzü: REST API (`bvt.api`) üzerinden fiyat grafikleri.

- `client`: API istemcisi (JSON → pandas DataFrame, geçici hatalarda yeniden deneme).
- `charts`: tarih aralığı ön ayarları, özet metrikler ve Plotly şekilleri (Streamlit'ten bağımsız, test edilir).
- `app`: Streamlit sayfası (`streamlit run src/bvt/dashboard/app.py`).
"""
