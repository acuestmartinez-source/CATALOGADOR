"""El catalogador, para la web: pregunta a la tienda qué estampas hay que identificar y devuelve la propuesta.

  python web.py pasada            una vuelta: lo pendiente, obra a obra
  python web.py pasada --ensayo   dice qué haría, sin llamar a Claude ni contestar a la web

La web solo guarda peticiones y propuestas (plugin «TDP · Identificar» de GESTOR_TDP, tienda/tdp-identificar):
ni llama a Claude ni tiene su clave. De la web llegan la foto principal, las medidas y la serie ya escrita, y nada
más (D-1840). Cada petición va firmada con una clave que solo sirve para esto:
TDP_WEB_URL (https://…/wp-json/tdp-identificar/v1) y TDP_WEB_CLAVE_FILE (el fichero con la clave; no se imprime).
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import ficha as F

MODELO = "claude-opus-5-6"   # el que mejor lee firmas y sellos (medido el 25/12/2026)
TOPE_PASADA_EUR = 5.0        # una vuelta no gasta más
TOPE_FOTO = 40 * 1024 * 1024
MISMA_ESTAMPA = ("ukiyo-e.org misma estampa", "museo misma estampa")
# campo de la ficha de la web → dato del catalogador
CAMPOS = {"artista": "autor", "titulo": "titulo", "serie": "serie", "editor": "editor", "fecha": "censor"}


def firma(clave: str, metodo: str, ruta: str, marca: str, cuerpo: bytes) -> str:
    """La misma cadena que comprueba `tdp_identificar_firma` en el plugin."""
    canon = "\n".join([metodo.upper(), ruta, marca, hashlib.sha256(cuerpo).hexdigest()])
    return hmac.new(clave.encode(), canon.encode(), hashlib.sha256).hexdigest()


def propuesta(ficha: dict | None, fuentes: dict[str, str] | None = None) -> dict:
    """La ficha del catalogador, como la entiende la web. «confirmado» solo con la misma estampa documentada y
    seguridad alta; «probable» con seguridad alta o media; lo demás no se manda (un hueco es mejor que un dato flojo).
    El título construido tampoco: es una descripción, no el título de la obra. Solo van fuentes que el agente abrió."""
    salida = {}
    for campo, dato in CAMPOS.items():
        d, valor, seguridad = F.dato(ficha, dato), F.valor(ficha, dato), F.fiabilidad(ficha, dato)
        if not valor or seguridad not in ("alta", "media") or (campo == "titulo" and d.get("construido")):
            continue
        confirmado = seguridad == "alta" and F.nivel(ficha, dato) in MISMA_ESTAMPA
        abiertas = [u for u in d.get("fuentes") or [] if isinstance(u, str) and u.startswith("https://")
                    and (fuentes is None or fuentes.get(u) in ("abierta", "base documentada"))]
        cajas = [c for c in d.get("cajas") or [] if isinstance(c, list) and len(c) == 4]
        salida[campo] = {"valor": valor, "seguridad": seguridad, "nivel": "confirmado" if confirmado else "probable",
                         "como": str(d.get("como") or "")[:600], "fuentes": abiertas[:6],
                         "recorte": [int(x) for x in cajas[0]] if cajas else None}
    return salida


class Web:
    def __init__(self, url: str, clave: str):
        self.url, self.clave = url.rstrip("/"), clave
        if not self.url.startswith("https://") and "//localhost" not in self.url and "//127.0.0.1" not in self.url:
            raise SystemExit("TDP_WEB_URL tiene que ser https.")
        self.base = "/" + self.url.split("/wp-json/", 1)[1]

    def pedir(self, metodo: str, ruta: str, cuerpo: dict | None = None) -> dict:
        datos = json.dumps(cuerpo, ensure_ascii=False).encode() if cuerpo is not None else b""
        marca = str(int(time.time()))
        cabeceras = {"X-TDP-Marca": marca, "X-TDP-Firma": firma(self.clave, metodo, self.base + ruta, marca, datos),
                     "Content-Type": "application/json", "User-Agent": "CATALOGADOR (Taller del Prado)"}
        pedido = urllib.request.Request(self.url + ruta, data=datos if metodo == "POST" else None, headers=cabeceras, method=metodo)
        with urllib.request.urlopen(pedido, timeout=60) as r:
            return json.loads(r.read().decode("utf-8"))


def bajar_foto(url: str, destino: Path, sitio: str) -> Path:
    """La foto principal, solo del mismo sitio que la cola y con tope de tamaño."""
    if urllib.parse.urlsplit(url).hostname != urllib.parse.urlsplit(sitio).hostname:
        raise ValueError("la foto no es del sitio de la tienda")
    ruta = destino / ("foto" + (Path(urllib.parse.urlsplit(url).path).suffix.lower() or ".jpg"))
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "CATALOGADOR (Taller del Prado)"}), timeout=120) as r:
        datos = r.read(TOPE_FOTO + 1)
    if len(datos) > TOPE_FOTO:
        raise ValueError("la foto pesa demasiado")
    ruta.write_bytes(datos)
    return ruta


def pasada(web: Web, catalogar, ensayo: bool = False, tope: float = TOPE_PASADA_EUR) -> float:
    """Una vuelta por la cola. `catalogar(obra, fotos, serie)` devuelve lo que `agente.catalogar`. Devuelve lo gastado."""
    gastado = 0.0
    for p in web.pedir("GET", "/cola").get("pendientes", []):
        if gastado >= tope:
            print(f"Tope de la pasada ({tope:.2f} €): lo demás, en la siguiente.")
            break
        if ensayo:
            print(f"obra {p['obra']}: se identificaría ({p.get('alto_cm')} × {p.get('ancho_cm')} cm)")
            continue
        try:
            web.pedir("POST", f"/cola/{p['peticion']}/tomar", {})
        except urllib.error.HTTPError as e:
            if e.code == 409:  # otra vuelta la tomó antes
                continue
            raise
        try:
            with tempfile.TemporaryDirectory() as carpeta:
                foto = bajar_foto(p["foto"], Path(carpeta), web.url)
                r = catalogar({"referencia": f"web-{p['obra']}", "alto_cm": p.get("alto_cm"), "ancho_cm": p.get("ancho_cm")},
                              [foto], p.get("serie_conocida"))
            gastado += r.get("coste_eur", 0.0)
            cuerpo = {"propuesta": propuesta(r.get("ficha"), r.get("fuentes_verificadas")), "modelo": r.get("modelo"), "coste_eur": r.get("coste_eur", 0.0)}
        except Exception as e:  # noqa: BLE001 · una obra que falla no para la cola, y la ficha lo dice
            cuerpo = {"fallo": f"No se ha podido identificar ({type(e).__name__})."}
        web.pedir("POST", f"/cola/{p['peticion']}/resultado", cuerpo)
        print(f"obra {p['obra']}: {'fallida' if 'fallo' in cuerpo else ', '.join(cuerpo['propuesta']) or 'sin propuesta'}")
    return gastado


def main() -> None:
    import agente
    import catalogador

    sys.stdout.reconfigure(encoding="utf-8")
    catalogador.cargar_env()
    orden = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    orden.add_argument("que", choices=["pasada"])
    orden.add_argument("--ensayo", action="store_true")
    orden.add_argument("--modelo", default=MODELO)
    args = orden.parse_args()
    fichero = Path(os.environ.get("TDP_WEB_CLAVE_FILE", "/run/secrets/tdp_web_clave"))
    if not os.environ.get("TDP_WEB_URL") or not fichero.exists():
        raise SystemExit("Faltan TDP_WEB_URL o el fichero de TDP_WEB_CLAVE_FILE.")
    web = Web(os.environ["TDP_WEB_URL"], fichero.read_text(encoding="utf-8").strip())
    cliente = None if args.ensayo else agente.cliente()
    gastado = pasada(web, lambda obra, fotos, serie: agente.catalogar(
        cliente, obra, fotos, modelo=args.modelo, con_web=False, serie_conocida=serie), ensayo=args.ensayo)
    print(f"Gastado en esta pasada: {gastado:.2f} €")


if __name__ == "__main__":
    main()
