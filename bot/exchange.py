"""Binance USDT-M Futures baglantisi (ccxt) + guvenlik kontrolleri."""
import logging
import time

import ccxt

log = logging.getLogger("exchange")


def make_exchange(cfg):
    ex = ccxt.binanceusdm(
        {
            "apiKey": cfg.api_key,
            "secret": cfg.api_secret,
            "enableRateLimit": True,
            "options": {"adjustForTimeDifference": True},
        }
    )
    if cfg.testnet:
        ex.set_sandbox_mode(True)
    return ex


def assert_key_safety(ex, testnet: bool) -> None:
    """API anahtarinda cekim yetkisi varsa botu calistirmayi REDDET.

    Anahtar sizsa bile para cekilememesi bu botun temel guvenlik varsayimidir.
    (Testnet anahtarlarinda bu endpoint yoktur, kontrol atlanir.)
    """
    if testnet:
        return
    restrictions = ex.sapi_get_account_apirestrictions()
    if restrictions.get("enableWithdrawals"):
        raise SystemExit(
            "GUVENLIK: API anahtarinda 'Enable Withdrawals' acik. "
            "Binance'te anahtari sadece Futures yetkisiyle yeniden olusturun."
        )
    if not restrictions.get("ipRestrict"):
        log.warning(
            "UYARI: API anahtarinda IP kisitlamasi yok. Railway'de sabit cikis IP'si "
            "kullaniyorsaniz anahtari o IP ile sinirlandirmaniz onerilir."
        )


def prepare_symbol(ex, symbol: str, leverage: int) -> None:
    """Sembol icin kaldirac ve marjin modunu ayarlar (bir kez, acilista).
    Binance varsayilani 20x olabilir - biz dusuk kaldiracla genis likidasyon
    tamponu istiyoruz."""
    try:
        ex.set_margin_mode("cross", symbol)
    except Exception:
        pass  # zaten cross ise borsa hata dondurur, sorun degil
    try:
        ex.set_leverage(leverage, symbol)
    except Exception as exc:
        log.warning("%s kaldirac ayarlanamadi: %s", symbol, exc)


def adjust_quantity(ex, symbol: str, qty: float, price: float,
                    stop_distance: float, intended_risk: float) -> float:
    """Miktari borsa hassasiyetine ve minimum emir kurallarina uydurur.

    Kucuk sermayede istenen miktar borsa minimumunun altinda kalabilir.
    Minimuma YUKARI yuvarlamaya ancak gercek risk hedeflenen riskin 2 katini
    asmiyorsa izin verilir; asiyorsa islem atlanir (0 doner).
    """
    market = ex.market(symbol)
    limits = market.get("limits", {})
    min_qty = (limits.get("amount") or {}).get("min") or 0.0
    min_notional = (limits.get("cost") or {}).get("min") or 5.0

    candidate = max(qty, min_qty, min_notional / price)
    candidate = float(ex.amount_to_precision(symbol, candidate))
    if candidate < min_qty or candidate * price < min_notional:
        # hassasiyet asagi yuvarladi, bir adim yukari dene
        step = (market.get("precision") or {}).get("amount")
        step = step if isinstance(step, float) and step > 0 else 10 ** -(step or 3)
        candidate = float(ex.amount_to_precision(symbol, candidate + step))
    actual_risk = candidate * stop_distance
    if candidate <= 0 or actual_risk > 2 * intended_risk:
        log.info("%s: miktar borsa minimumuna sigmadi (risk %.2f > 2x hedef %.2f), atlandi",
                 symbol, actual_risk, intended_risk)
        return 0.0
    return candidate


def fetch_conditional_orders(ex, symbol: str):
    """Kosullu (stop) emir deposunu okur. ccxt 4.5.x binanceusdm'de
    STOP_MARKET emirleri ayri depoda yasar ve ancak {'stop': True}
    parametresiyle gorunur (probe ile dogrulandi)."""
    try:
        return ex.fetch_open_orders(symbol, params={"stop": True})
    except Exception as exc:
        log.warning("%s kosullu emirler okunamadi: %s", symbol, exc)
        return []


def cancel_all_symbol_orders(ex, symbol: str) -> bool:
    """Semboldeki TUM acik emirleri iptal eder - IKI depoyu birden:

    1) Kosullu depo (STOP_MARKET'lerin yasadigi yer): toplu iptal denenir,
       desteklenmiyorsa tek tek ID ile silinir ({'stop': True} ile).
    2) Klasik depo: ham DELETE allOpenOrders (zararsiz, garanti temizlik).
    """
    ok = True
    try:
        ex.cancel_all_orders(symbol, params={"stop": True})
    except Exception:
        for o in fetch_conditional_orders(ex, symbol):
            try:
                ex.cancel_order(o["id"], symbol, params={"stop": True})
            except Exception as exc:
                log.warning("%s kosullu emir %s iptal edilemedi: %s",
                            symbol, o.get("id"), exc)
                ok = False
    try:
        ex.fapiPrivateDeleteAllOpenOrders({"symbol": ex.market_id(symbol)})
    except Exception:
        try:
            ex.cancel_all_orders(symbol)
        except Exception as exc:
            log.warning("%s klasik depo temizlenemedi: %s", symbol, exc)
    # dogrulama: kosullu depoda kalan var mi?
    kalan = len(fetch_conditional_orders(ex, symbol))
    if kalan:
        log.warning("%s: iptal sonrasi kosullu depoda %d emir kaldi", symbol, kalan)
        ok = False
    return ok


def _position_risk(ex, market_id: str):
    """Ham positionRisk sorgusu (sembol bazli). Basarili cagri sifir
    pozisyonu da ACIKCA soyler - ccxt'nin sifirlari gizlemesinden etkilenmez.
    Basarisizsa None doner."""
    for meth in ("fapiPrivateV2GetPositionRisk", "fapiPrivateV3GetPositionRisk",
                 "fapiPrivateGetPositionRisk"):
        fn = getattr(ex, meth, None)
        if fn is None:
            continue
        try:
            return fn({"symbol": market_id})
        except Exception as exc:
            log.debug("%s %s basarisiz: %s", meth, market_id, exc)
    return None


def fetch_net_positions(ex, symbols):
    """Borsadaki net pozisyonlar: ({symbol: +qty/-qty/0}, dogrulanan semboller).

    Sembol basina ham positionRisk sorgusu yapilir: basarili cevap (bos liste
    dahil) kesin bilgidir - bos/sifir = pozisyon kapali. Yalnizca sorgunun
    kendisi basarisizsa sembol 'seen' disinda kalir ve cagiran taraf onu
    SONUCSUZ sayar (silme/iptal yapmaz).
    """
    result = {s: 0.0 for s in symbols}
    seen = set()
    for s in symbols:
        rows = _position_risk(ex, ex.market_id(s))
        if rows is None:
            continue
        result[s] = sum(float(r.get("positionAmt") or 0.0) for r in rows)
        seen.add(s)
    return result, seen


def fetch_ohlcv_df(ex, symbol: str, timeframe: str, limit: int = 300):
    import pandas as pd

    raw = ex.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
    df = pd.DataFrame(raw, columns=["ts", "open", "high", "low", "close", "volume"])
    df["ts"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
    df = df.set_index("ts")
    # Son bar henuz kapanmamis olabilir; sinyaller sadece kapanmis barlardan uretilir.
    return df.iloc[:-1]


def fetch_exit_fill(ex, symbol: str, side: str, qty: float, since_ms: int):
    """Borsada (stop vb.) kapanan pozisyonun gercek cikis fiyatini bulur.

    Kapanis yonundeki EN YENI dolumlardan geriye dogru, kapanan toplam miktar
    dolana kadar toplayip agirlikli ortalama fiyat dondurur. Ayni sembolde
    daha once kapanmis baska bir kolun dolumlari boylece karismaz.
    Donus: (fiyat, zaman_ms) ya da bulunamazsa (None, None).
    """
    close_side = "sell" if side == "long" else "buy"
    # Binance userTrades tek sorguda en fazla 7 gunluk aralik verir; baslangic
    # daha eskiyse kapanis dolumlari pencerenin disinda kalir.
    week_ago_ms = int(time.time() * 1000) - 6 * 24 * 3600 * 1000
    trades = ex.fetch_my_trades(symbol, since=max(since_ms, week_ago_ms), limit=500)
    fills = sorted((t for t in trades if t.get("side") == close_side),
                   key=lambda t: t["timestamp"], reverse=True)
    got, notional, last_ts = 0.0, 0.0, None
    for t in fills:
        amt = float(t["amount"])
        take = min(amt, qty - got)
        notional += take * float(t["price"])
        got += take
        last_ts = last_ts or t["timestamp"]
        if got >= qty * 0.999:
            break
    if got <= 0:
        return None, None
    return notional / got, last_ts


TRANSFER_INCOME_TYPES = {"TRANSFER", "INTERNAL_TRANSFER", "WELCOME_BONUS"}


def fetch_net_transfers(ex, start_ms: int) -> float:
    """start_ms'ten bu yana USDT-M cuzdanina NET yatirilan/cekilen toplam.

    Pozitif = para yatirilmis, negatif = para cekilmis. Kaynak, livereport ile
    ayni income kayitlaridir; kill-switch ve raporlar bu tutari zarar/kar
    hesabindan ayirmak icin kullanir.
    """
    total, cursor = 0.0, start_ms
    while True:
        batch = ex.fapiPrivateGetIncome({"startTime": cursor, "limit": 1000})
        if not batch:
            break
        for r in batch:
            if r.get("incomeType") in TRANSFER_INCOME_TYPES:
                total += float(r["income"])
        if len(batch) < 1000:
            break
        cursor = int(batch[-1]["time"]) + 1
    return total


def current_funding_rate(ex, symbol: str) -> float:
    try:
        fr = ex.fetch_funding_rate(symbol)
        return float(fr.get("fundingRate") or 0.0)
    except Exception as exc:
        log.warning("%s funding orani alinamadi: %s", symbol, exc)
        return 0.0
