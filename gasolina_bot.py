"""Aviso diario: ¿repostar gasolina 95 hoy o esperar? (provincia de Alicante)

Cada día:
  1. Baja los precios reales de todas las gasolineras de la provincia (API del Ministerio).
  2. Mide la gasolina mayorista (RBOB), el Brent y el EUR/USD (Yahoo Finance).
  3. Mide el tono de las noticias geopolíticas sobre petróleo (GDELT, gratis).
  4. Decide REPOSTA / ESPERA / NEUTRO y lo publica en la web (docs/datos.json).
  5. Guarda el dato del día y, con el tiempo, mide su propio acierto real.

Idea clave: el precio del surtidor tarda 1-2 semanas en copiar al mayorista. Si el
mayorista de los últimos días ya se ha movido y el surtidor aún no, se puede anticipar.
"""
import html
import json
import os
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import requests

# ---------- Ajustes ----------
PROVINCIA = "03"  # Alicante
# El Ministerio trasladó el servicio a energia.serviciosmin.gob.es (mismas rutas y mismo JSON).
# El dominio antiguo da 503 desde el 2 de diciembre de 2026. Ambos son respaldo del Geoportal.
RUTA_MINETUR = f"PreciosCarburantes/EstacionesTerrestres/FiltroProvincia/{PROVINCIA}"
URLS_MINETUR = [
    f"https://energia.serviciosmin.gob.es/ServiciosRestCarburantes/{RUTA_MINETUR}",
    f"https://sedeaplicaciones.minetur.gob.es/ServiciosRESTCarburantes/{RUTA_MINETUR}",
]
CSV = Path("data/precios_alicante.csv")
HIST_MIN = Path("data/historico_ministerio.csv")   # lo crea backtest.py
WEB = Path("docs/datos.json")                       # lo lee docs/index.html
WEB_EESS = Path("docs/gasolineras.json")            # gasolineras con coordenadas: buscador "cerca de ti"
LITROS = 40          # tamaño de un repostaje típico
IVA = 1.21
PASO = 0.8           # fracción del cambio mayorista que acaba llegando al surtidor
FUERTE = 1.5         # el movimiento del mayorista supera 1,5 veces lo normal -> aviso REPOSTA/ESPERA
SUAVE = 0.75         # entre 0,75 y 1,5: solo se comenta la tendencia (DA IGUAL)
# Umbrales en céntimos del modelo antiguo: ya no se usan en el aviso, backtest.py los sigue usando
UMBRAL_SUBE = 0.7
UMBRAL_BAJA = -1.0
COLUMNAS = ["fecha", "media", "mediana", "minimo", "n", "senal", "exp_cts", "tono_z",
            "media_d", "minimo_d", "n_d", "senal_d"]   # las terminadas en _d son del diésel
COMBUSTIBLES = {
    "gasolina": {"nombre": "Gasolina 95", "campo": "precio gasolina 95 e5", "ref": "rbob_eur_l", "mayorista": "Gasolina"},
    "diesel": {"nombre": "Diésel", "campo": "precio gasoleo a", "ref": "gasoil_eur_l", "mayorista": "Gasóleo"},
}
NOTAS = {"diesel": "El aviso del diésel usa el mismo método que el de la gasolina y aún no se ha comprobado con datos históricos."}


# ---------- Datos ----------
CABECERAS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "es-ES,es;q=0.9",
}


class AdaptadorTLS(requests.adapters.HTTPAdapter):
    """TLS permisivo: algunos servidores públicos cortan la conexión con los cifrados modernos."""

    def init_poolmanager(self, *a, **k):
        import ssl
        ctx = ssl.create_default_context()
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        k["ssl_context"] = ctx
        return super().init_poolmanager(*a, **k)


def descargar(url, intentos=6):
    """GET con reintentos, alternando conexión normal y permisiva. El Ministerio corta a veces."""
    import urllib3
    urllib3.disable_warnings()
    ultimo = None
    for i in range(intentos):
        try:
            if i % 2 == 0:
                r = requests.get(url, headers=CABECERAS, timeout=90, verify=(i == 0))
            else:
                ses = requests.Session()
                ses.mount("https://", AdaptadorTLS())
                r = ses.get(url, headers=CABECERAS, timeout=90, verify=False)
            r.raise_for_status()
            return r
        except requests.exceptions.RequestException as e:
            ultimo = e
            print(f"Intento {i + 1}/{intentos} fallido: {e}")
            if i < intentos - 1:
                time.sleep(5 * (i + 1))
    raise ultimo


def _norm(k):
    k = k.replace("_x0020_", " ")
    return "".join(c for c in unicodedata.normalize("NFD", k) if unicodedata.category(c) != "Mn").lower().strip()


def valores_estaciones(estaciones):
    """Precios de cada combustible en una lista de gasolineras (tolera tildes y nombres XML)."""
    out = {k: [] for k in COMBUSTIBLES}
    for e in estaciones:
        ne = {_norm(k): v for k, v in e.items()}
        for k, c in COMBUSTIBLES.items():
            try:
                out[k].append(float((ne.get(c["campo"]) or "").replace(",", ".")))
            except ValueError:
                pass
    return out


def _num(v):
    try:
        return float((v or "").replace(",", "."))
    except ValueError:
        return None


def precios_provincia(estaciones=None):
    if estaciones is None:
        estaciones = descargar_estaciones()
    out = {}
    for clave, v in valores_estaciones(estaciones).items():
        if v:
            sr = pd.Series(v)
            out[clave] = {"media": sr.mean(), "mediana": sr.median(), "minimo": sr.min(), "n": len(sr)}
        else:
            out[clave] = None
    if out["gasolina"] is None:
        raise RuntimeError("El Ministerio no devolvió precios de gasolina 95")
    return out


def mercado(periodo="1y", intentos=3):
    """Yahoo Finance a veces falla con 'database is locked' (su caché local): se reintenta."""
    import yfinance as yf

    for i in range(intentos):
        try:
            return _mercado(yf, periodo)
        except Exception as e:
            print(f"Mercado: intento {i + 1}/{intentos} fallido: {e!r}")
            if i == intentos - 1:
                raise
            time.sleep(10 * (i + 1))


def _mercado(yf, periodo):
    raw = yf.download(["RB=F", "BZ=F", "HO=F", "EURUSD=X"], period=periodo, interval="1d",
                      auto_adjust=True, progress=False)["Close"]
    d = raw[["RB=F", "BZ=F", "EURUSD=X"]].dropna()
    d["rbob_eur_l"] = d["RB=F"] / 3.78541 / d["EURUSD=X"]   # USD/galón -> EUR/litro
    if len(d) < 40:
        raise RuntimeError("Pocos datos de mercado")
    d["brent_eur"] = d["BZ=F"] / d["EURUSD=X"]
    if "HO=F" in raw:                                      # gasóleo de Nueva York: referencia del diésel
        d["gasoil_eur_l"] = raw["HO=F"].reindex(d.index).ffill() / 3.78541 / d["EURUSD=X"]
    return d


GDELT = "https://api.gdeltproject.org/api/v2/doc/doc"
CONSULTA_GDELT = ('(oil OR crude OR OPEC OR Hormuz OR refinery) '
                  '(Iran OR Russia OR "Saudi Arabia" OR Israel OR Ukraine OR Libya OR Venezuela) '
                  'sourcelang:english')

# Palabras en titulares: empujan el precio del crudo al alza o a la baja
ALCISTAS = ["attack", "strike", "sanction", "outage", "disruption", "output cut", "production cut",
            "cut output", "shortage", "embargo", "blockade", "closure", "explosion", "drone",
            "escalat", "crunch", "tanker seized", "supply risk"]
BAJISTAS = ["ceasefire", "peace", "truce", "raise output", "increase output", "output hike",
            "glut", "surplus", "weak demand", "stockpile build", "reopen", "eases", "easing",
            "talks resume", "deal reached", "sanctions relief"]


def gdelt(params, intentos=3):
    """Petición a GDELT con reintentos. Si falla, imprime qué respondió realmente (para diagnosticar)."""
    for i in range(intentos):
        r = None
        try:
            r = requests.get(GDELT, params=params, headers=CABECERAS, timeout=60)
            return r.json()
        except Exception as e:
            estado = r.status_code if r is not None else None
            cuerpo = r.text[:300] if r is not None else ""
            print(f"GDELT intento {i + 1}/{intentos}: {e} | estado={estado} | respuesta={cuerpo!r}")
            time.sleep(10)  # GDELT pide ~1 petición cada 5 s
    return None


def geopolitica():
    """Devuelve (tono_z, sesgo). Ninguno se muestra: solo ajustan la decisión.
    tono_z: tono de las noticias de hoy vs. lo normal (muy negativo = tensión = riesgo de subida).
    sesgo: -1..+1, balance de palabras alcistas/bajistas en titulares recientes."""
    tono_z, sesgo = None, None
    js = gdelt({"query": CONSULTA_GDELT, "mode": "timelinetone", "format": "json", "timespan": "30d"})
    try:
        datos = js["timeline"][0]["data"]
        idx = pd.to_datetime([p["date"] for p in datos], format="%Y%m%dT%H%M%SZ")
        s = pd.Series([p["value"] for p in datos], index=idx).resample("D").mean().dropna()
        if len(s) >= 10 and s.std() > 0:
            tono_z = float((s.iloc[-3:].mean() - s.mean()) / s.std())
    except Exception as e:
        print("GDELT tono no utilizable:", repr(e))
    time.sleep(10)
    js = gdelt({"query": CONSULTA_GDELT, "mode": "artlist", "format": "json",
                "maxrecords": 75, "timespan": "2d", "sort": "datedesc"})
    try:
        titulos = [a["title"].lower() for a in js.get("articles", []) if a.get("title")]
        if len(titulos) >= 10:
            alza = sum(any(k in t for k in ALCISTAS) for t in titulos)
            baja = sum(any(k in t for k in BAJISTAS) for t in titulos)
            sesgo = (alza - baja) / len(titulos)
        print(f"GDELT: tono_z={tono_z}, titulares={len(titulos)}, sesgo={sesgo}")
    except Exception as e:
        print("GDELT titulares no utilizables:", repr(e))
    return tono_z, sesgo


# ---------- Decisión ----------
def decidir(mkt, tono_z, sesgo=None, ref="rbob_eur_l"):
    r = mkt[ref].dropna()
    if len(r) < 40:
        raise RuntimeError("Pocos datos de mercado")
    nuevo = r.iloc[-3:].mean()                 # lo que cuesta ahora la gasolina mayorista
    reflejado = r.iloc[-11:-4].mean()          # lo que el surtidor ya está copiando
    gap = nuevo - reflejado
    hist = (r.rolling(3).mean() - r.shift(4).rolling(7).mean()).dropna()
    sigma = hist.std() * IVA * 100 * PASO      # lo "normal" que se mueve esto, en céntimos
    exp_cts = gap * IVA * 100 * PASO
    # Las noticias solo empujan (máx. ±0,6 cts): por sí solas no activan un aviso
    ajuste_geo = 0.0 if tono_z is None else max(-0.4, min(0.4, -0.2 * tono_z))
    if sesgo is not None:
        ajuste_geo += max(-0.2, min(0.2, sesgo))
    exp_cts += ajuste_geo
    z = exp_cts / sigma if sigma > 0 else 0.0   # cuántas veces lo normal se ha movido el mayorista
    if z >= FUERTE:
        senal = "REPOSTA"
    elif z <= -FUERTE:
        senal = "ESPERA"
    else:
        senal = "NEUTRO"
    tendencia_mercado = "alza" if z >= SUAVE else "baja" if z <= -SUAVE else "estable"
    conf = "alta" if abs(z) >= FUERTE else "media" if abs(z) >= SUAVE else "baja"
    cambio_may = (nuevo / reflejado - 1) * 100
    brent_7d = (mkt["brent_eur"].iloc[-1] / mkt["brent_eur"].iloc[-6] - 1) * 100
    return {"senal": senal, "exp_cts": exp_cts, "z": z, "conf": conf, "mercado": tendencia_mercado,
            "cambio_may": cambio_may, "brent_7d": brent_7d, "ajuste_geo": ajuste_geo}


# ---------- Histórico y acierto ----------
def cargar():
    df = pd.read_csv(CSV) if CSV.exists() else pd.DataFrame(columns=COLUMNAS)
    for c in COLUMNAS:
        if c not in df:
            df[c] = float("nan")   # archivos antiguos sin las columnas del diésel
    return df


def guardar(df, fila):
    df = df[df["fecha"] != fila["fecha"]]
    df = pd.concat([df, pd.DataFrame([fila])], ignore_index=True)
    CSV.parent.mkdir(exist_ok=True)
    df[COLUMNAS].to_csv(CSV, index=False)


def acierto(df, med="media", sen="senal"):
    """Compara cada aviso con el precio real 7-9 días después. Si el precio no cambió, no cuenta."""
    d = df.copy()
    d["fecha"] = pd.to_datetime(d["fecha"])
    d = d.set_index("fecha").sort_index()
    ok = tot = 0
    for f, row in d.iterrows():
        if row[sen] not in ("REPOSTA", "ESPERA"):
            continue
        fut = d.loc[(d.index >= f + pd.Timedelta(days=7)) &
                    (d.index <= f + pd.Timedelta(days=9)), med].dropna()
        if fut.empty or pd.isna(row[med]):
            continue
        dif = fut.iloc[0] - row[med]
        if abs(dif) < 0.002:
            continue
        tot += 1
        ok += (dif > 0) == (row[sen] == "REPOSTA")
    return ok, tot


# ---------- Mensaje ----------
PALABRA = {"REPOSTA": "reposta", "ESPERA": "espera", "NEUTRO": "da igual"}


def mensaje(p, dec, ok, tot, tendencia, aviso_precios=None, manana=None):
    emoji = {"REPOSTA": "🟢", "ESPERA": "🟡", "NEUTRO": "⚪"}[dec["senal"]]
    if dec["senal"] == "REPOSTA":
        titulo = "REPOSTA HOY: el mercado ha subido con fuerza y el surtidor aún no lo ha reflejado"
    elif dec["senal"] == "ESPERA":
        titulo = "ESPERA unos días: el mercado ha bajado con fuerza y el surtidor aún no lo ha reflejado"
    elif dec["mercado"] == "alza":
        titulo = "DA IGUAL: el mercado apunta algo al alza, pero sin señal fuerte"
    elif dec["mercado"] == "baja":
        titulo = "DA IGUAL: el mercado apunta algo a la baja, pero sin señal fuerte"
    else:
        titulo = "DA IGUAL: mercado estable, reposta cuando te toque"
    t = ["⛽ <b>Gasolina 95 · Provincia de Alicante</b>",
         (f"Hoy: media {p['media']:.3f} €/L · mínimo {p['minimo']:.3f} ({p['n']} gasolineras)"
          if p else f"⚠️ No pude leer los precios del surtidor hoy ({html.escape(str(aviso_precios))}). "
                    "El aviso se basa solo en el mercado mayorista."),
         "", f"{emoji} <b>{titulo}</b>", "",
         f"Gasolina mayorista (3 días) vs. lo que ya refleja el surtidor: {dec['cambio_may']:+.1f}%",
         f"Brent en 5 días: {dec['brent_7d']:+.1f}%"]
    if manana is not None:
        antes = f"{manana['media']:.3f} €/L, aviso de la mañana: {PALABRA.get(manana['senal'], manana['senal'])}"
        if p:
            dif = (p["media"] - manana["media"]) * 100
            t.insert(2, f"🔄 Desde esta mañana ({antes}): {dif:+.1f} cts/L en la media")
        else:
            t.insert(2, f"🔄 Esta mañana: {antes}")
    if tendencia is not None:
        t.append(f"Surtidor en la última semana: {tendencia:+.1f} cts/L")
    if dec["ajuste_geo"] > 0.2:
        t.append("Noticias: tensión geopolítica por encima de lo normal")
    elif dec["ajuste_geo"] < -0.2:
        t.append("Noticias: tono más calmado de lo normal")
    t += ["", "Orientativo: el mercado explica solo una parte pequeña del precio del surtidor."]
    if tot >= 10:
        t.append(f"Acierto real de los avisos: {ok / tot:.0%} ({ok}/{tot} comprobados)")
    return "\n".join(t)


def historia(clave, dias=120):
    """Precio medio y mínimo diarios del combustible: histórico del Ministerio + registros propios del bot."""
    sfx = "" if clave == "gasolina" else "_d"
    ren = {f"media{sfx}": "media", f"minimo{sfx}": "minimo", f"senal{sfx}": "senal"}
    partes = []
    if HIST_MIN.exists():
        h = pd.read_csv(HIST_MIN)
        if f"media{sfx}" in h:
            partes.append(h[["fecha", f"media{sfx}", f"minimo{sfx}"]].rename(columns=ren))
    propio = cargar()
    if len(propio):
        partes.append(propio[["fecha", f"media{sfx}", f"minimo{sfx}", f"senal{sfx}"]].rename(columns=ren))
    if not partes:
        return []
    df = pd.concat(partes, ignore_index=True).drop_duplicates("fecha", keep="last")
    df["media"] = pd.to_numeric(df["media"], errors="coerce")
    df["minimo"] = pd.to_numeric(df["minimo"], errors="coerce")
    if "senal" not in df:
        df["senal"] = None
    df = df.dropna(subset=["media"]).sort_values("fecha").tail(dias)
    return [{"fecha": f["fecha"], "media": round(float(f["media"]), 3),
             "minimo": None if pd.isna(f["minimo"]) else round(float(f["minimo"]), 3),
             "senal": f["senal"] if isinstance(f["senal"], str) else None} for _, f in df.iterrows()]


def publicar_web(combustibles):
    """Escribe docs/datos.json (lo que muestra la web pública). combustibles = {clave: (precios, decisión)}."""
    hoy = pd.Timestamp.today().normalize()
    out = {}
    for clave, par in combustibles.items():
        if not par:
            continue
        p, dec = par
        hist = historia(clave)
        previos = [r for r in hist if hoy - pd.Timestamp(r["fecha"]) >= pd.Timedelta(days=7)]
        semana = None
        if previos and (hoy - pd.Timestamp(previos[-1]["fecha"])).days <= 10:
            semana = round((p["media"] - previos[-1]["media"]) * 100, 1)
        g = dec["ajuste_geo"]
        c = COMBUSTIBLES[clave]
        out[clave] = {
            "nombre": c["nombre"], "mayorista": c["mayorista"],
            "precio": {"media": round(float(p["media"]), 3), "minimo": round(float(p["minimo"]), 3), "n": int(p["n"])},
            "senal": dec["senal"], "mercado": dec["mercado"], "z": round(float(dec["z"]), 2),
            "mayorista_pct": round(float(dec["cambio_may"]), 1), "brent_pct": round(float(dec["brent_7d"]), 1),
            "noticias": "tension" if g > 0.2 else "calma" if g < -0.2 else "normal",
            "semana_cts": semana, "nota": NOTAS.get(clave, ""), "historico": hist,
        }
    datos = {"actualizado": datetime.now(timezone.utc).isoformat(timespec="minutes"),
             "zona": "provincia de Alicante", "combustibles": out}
    WEB.parent.mkdir(exist_ok=True)
    WEB.write_text(json.dumps(datos, ensure_ascii=False), encoding="utf-8")


def publicar_gasolineras(estaciones):
    """Escribe docs/gasolineras.json: cada gasolinera de venta al público con su dirección,
    coordenadas y precios. La web lo usa para buscar la más barata cerca del usuario."""
    lista = []
    for e in estaciones:
        ne = {_norm(k): v for k, v in e.items()}
        if (ne.get("tipo venta") or "P").strip().upper() == "R":   # venta restringida (socios): no sirve a cualquiera
            continue
        lat, lon = _num(ne.get("latitud")), _num(ne.get("longitud (wgs84)"))
        if lat is None or lon is None:
            continue
        precios = {k: _num(ne.get(c["campo"])) for k, c in COMBUSTIBLES.items()}
        if not any(precios.values()):
            continue
        lista.append({
            "id": ne.get("ideess", ""), "rotulo": (ne.get("rotulo") or "").strip(),
            "direccion": (ne.get("direccion") or "").strip(), "localidad": (ne.get("localidad") or "").strip(),
            "cp": (ne.get("c.p.") or "").strip(), "horario": (ne.get("horario") or "").strip(),
            "lat": round(lat, 6), "lon": round(lon, 6),
            **{k: v for k, v in precios.items() if v},
        })
    if not lista:
        raise RuntimeError("ninguna gasolinera con coordenadas")
    datos = {"actualizado": datetime.now(timezone.utc).isoformat(timespec="minutes"), "gasolineras": lista}
    WEB_EESS.parent.mkdir(exist_ok=True)
    WEB_EESS.write_text(json.dumps(datos, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


GEOPORTAL = "https://geoportalgasolineras.es/geoportal/rest/busquedaEstaciones"
PRODUCTOS_GEOPORTAL = {"Precio Gasolina 95 E5": 1, "Precio Gasoleo A": 4}   # ids de rest/productosTerrestres


def _coma(v):
    return "" if v is None else f"{v}".replace(".", ",")


def estaciones_geoportal():
    """Precios del Geoportal de Gasolineras (la web oficial del Ministerio), con el mismo formato
    que la API REST. Desde diciembre de 2026 la API REST no responde a GitHub y el Geoportal sí.
    Son dos consultas: gasolina 95 y gasóleo A."""
    porid = {}
    for campo, producto in PRODUCTOS_GEOPORTAL.items():
        filtro = {"tipoEstacion": "EESS", "idProvincia": PROVINCIA, "idMunicipio": None,
                  "idProducto": producto, "rotulo": "", "eessEconomicas": False,
                  "conPlanesDescuento": False, "horarioInicial": None, "horarioFinal": None,
                  "calle": "", "numero": "", "codPostal": "", "tipoVenta": None, "tipoServicio": None,
                  "idOperador": None, "nombrePlan": "", "idTipoDestinatario": None}
        error = None
        for i in range(3):
            try:
                r = requests.post(GEOPORTAL, json=filtro, timeout=90,
                                  headers={**CABECERAS, "Accept": "application/json"})
                r.raise_for_status()
                lista = r.json()["estaciones"]
                break
            except Exception as e:
                error = e
                print(f"Geoportal intento {i + 1}/3 fallido: {e}")
                time.sleep(5 * (i + 1))
        else:
            raise error
        for x in lista:
            e = x.get("estacion") or {}
            if e.get("id") is None:
                continue
            fila = porid.setdefault(e["id"], {
                "IDEESS": str(e["id"]), "Rótulo": e.get("rotulo") or "",
                "Dirección": e.get("direccion") or "", "Localidad": (e.get("localidad") or "").strip(),
                "C.P.": e.get("codPostal") or "", "Horario": e.get("horario") or "",
                "Latitud": _coma(e.get("coordenadaY_dec")), "Longitud (WGS84)": _coma(e.get("coordenadaX_dec")),
                "Tipo Venta": e.get("tipoVenta") or "P",
            })
            fila[campo] = _coma(x.get("precio"))
    if len(porid) < 50:
        raise RuntimeError(f"el Geoportal solo devolvió {len(porid)} gasolineras")
    return list(porid.values())


def descargar_estaciones():
    """Primero el Geoportal; si falla, la API REST (dominio nuevo y el antiguo)."""
    try:
        return estaciones_geoportal()
    except Exception as e:
        print(f"Geoportal no responde: {e}")
        error = e
    for url in URLS_MINETUR:
        try:
            r = descargar(url, intentos=2)
            return json.loads(r.content.decode("utf-8-sig"))["ListaEESSPrecio"]
        except Exception as e:
            print(f"{url.split('/')[2]} no responde: {e}")
            error = e
    raise error


def enviar(texto):
    """Antes mandaba el aviso por Telegram. Ya no se envía nada: solo queda en el log."""
    print(texto)


def paso(nombre, fn):
    try:
        return fn()
    except Exception as e:
        raise RuntimeError(f"{nombre}: {e}") from e


def main():
    # El workflow lanza dos intentos al día: el de reserva solo trabaja si el primero no pudo,
    # así que un día normal se consulta al Ministerio una sola vez. Solo el último intento
    # (o una ejecución manual) avisa si no hay forma de leer los precios.
    ultimo = os.environ.get("ULTIMO_INTENTO", "true").lower() == "true"
    peticion = os.environ.get("PETICION", "false").lower() == "true"  # lanzado a mano o desde Telegram
    hoy = pd.Timestamp.today().strftime("%Y-%m-%d")
    df = cargar()
    fila_hoy = df[df["fecha"] == hoy]
    manana = fila_hoy.iloc[0] if (peticion and not fila_hoy.empty) else None
    if not peticion and not fila_hoy.empty:
        print("Ya se envió el aviso de hoy; nada que hacer.")
        return
    try:
        try:
            estaciones = paso("Precios del Ministerio", descargar_estaciones)
            p_all, aviso = paso("Precios del Ministerio", lambda: precios_provincia(estaciones)), None
        except Exception as e:
            if not ultimo:
                print(f"{e}. Se reintentará en la próxima ejecución del día.")
                return
            estaciones, p_all, aviso = None, None, e  # último intento: se avisa solo con el mercado
        if estaciones:
            try:
                publicar_gasolineras(estaciones)
            except Exception as e:
                print("No se pudo publicar la lista de gasolineras:", repr(e))
        p = p_all["gasolina"] if p_all else None
        p_d = p_all.get("diesel") if p_all else None
        mkt = paso("Mercado (Yahoo Finance)", mercado)
        tono_z, sesgo = geopolitica()
        dec = decidir(mkt, tono_z, sesgo)
        dec_d = None
        if p_d:
            try:
                dec_d = decidir(mkt, tono_z, sesgo, ref="gasoil_eur_l")
            except Exception as e:
                print("Diésel no disponible:", repr(e))
        tendencia = None
        if p:
            if manana is None:  # una consulta a petición no pisa el dato de la mañana
                fila = {"fecha": hoy, "media": round(p["media"], 4),
                        "mediana": round(p["mediana"], 4), "minimo": p["minimo"], "n": p["n"],
                        "senal": dec["senal"], "exp_cts": round(dec["exp_cts"], 2),
                        "tono_z": None if tono_z is None else round(tono_z, 2)}
                if p_d and dec_d:
                    fila.update({"media_d": round(p_d["media"], 4), "minimo_d": p_d["minimo"],
                                 "n_d": p_d["n"], "senal_d": dec_d["senal"]})
                guardar(df, fila)
                df = cargar()
            d = df.copy()
            d["fecha"] = pd.to_datetime(d["fecha"])
            hace7 = d[d["fecha"] <= pd.Timestamp(hoy) - pd.Timedelta(days=7)]
            tendencia = None if hace7.empty else (p["media"] - hace7.iloc[-1]["media"]) * 100
        if p:
            try:
                publicar_web({"gasolina": (p, dec), "diesel": (p_d, dec_d) if p_d and dec_d else None})
            except Exception as e:
                print("No se pudo actualizar la web:", repr(e))
        ok, tot = acierto(df) if len(df) else (0, 0)
        enviar(mensaje(p, dec, ok, tot, tendencia, aviso, manana))
        if aviso:  # sin precios del Ministerio la web no se actualiza: que GitHub lo marque en rojo
            raise RuntimeError(f"Sin datos del Ministerio, la web no se ha actualizado ({aviso})")
    except Exception as e:
        if not ultimo:
            print(f"Error: {e}. Se reintentará en la próxima ejecución del día.")
            return
        try:
            enviar(f"⚠️ El bot de gasolina falló hoy: {html.escape(str(e))}")
        finally:
            raise


if __name__ == "__main__":
    main()
