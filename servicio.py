"""El modo servicio: CATALOGADOR como programa auxiliar del Gestor, hablándose solo por ficheros (§7).

  python servicio.py [--intercambio RUTA] [--imagenes RUTA] [--desde HH:MM] [--hasta HH:MM] [--una-vez] [--en-seco]

Vigila `para_catalogador/cola.jsonl`; por cada petición nueva escribe su estado en
`de_catalogador/estado.jsonl` y, al terminar, la propuesta en `de_catalogador/fichas.jsonl`.
Lee `para_catalogador/aceptadas.jsonl` y pasa lo aceptado a la biblioteca propia, a la memoria
de series y al conjunto de oro. Aplica `para_catalogador/biblioteca_correcciones.jsonl` y publica
la biblioteca en `de_catalogador/biblioteca.jsonl` (con sus recortes en `de_catalogador/biblioteca/`)
cuando cambia. Es idempotente: lo hecho queda apuntado en `datos/servicio.json`
y no se repite. Las peticiones de un mismo grupo se hacen seguidas, para que la primera documente
la serie y las demás la aprovechen. Nunca escribe en el Gestor ni en la tienda.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath, PureWindowsPath

import agente
import biblioteca
import ficha as F
from catalogador import MEMORIA, cargar_env, fuera_de_hora, hora, horario

RAIZ = Path(__file__).resolve().parent
HECHO = RAIZ / "datos" / "servicio.json"
ESPERA_S = 15
_cerrojo = threading.Lock()


def _ahora() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def leer_jsonl(ruta: Path) -> list[dict]:
    """Las filas de un fichero del intercambio, sin la cabecera. Un fichero a medio escribir no tumba nada,
    y uno que no está en UTF-8 se avisa y no da ninguna fila, así que nada suyo queda hecho."""
    if not ruta.exists():
        return []
    texto = _texto_utf8(ruta)
    if texto is None:
        print(f"intercambio: {ruta.name} no está en UTF-8; se vuelve a leer en la vuelta siguiente", flush=True)
        return []
    filas = []
    for linea in texto.splitlines():
        try:
            fila = json.loads(linea)
        except (ValueError, RecursionError):  # una línea rota, o anidada sin fondo, se salta (D-1037 del Gestor)
            continue
        if isinstance(fila, dict) and "formato" not in fila:
            filas.append(fila)
    return filas


def _texto_utf8(ruta: Path) -> str | None:
    try:
        return ruta.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None


def _existe(ruta: Path) -> bool:
    """`exists()` sobre una ruta que viene de fuera: un nombre demasiado largo (ENAMETOOLONG) o sin permiso
    no tumba la vuelta, es una foto que no está."""
    try:
        return ruta.exists()
    except OSError:
        return False


def anadir(ruta: Path, fila: dict, formato: str) -> None:
    """Añade una línea entera; si el fichero no existe, lo estrena con su cabecera."""
    with _cerrojo:
        ruta.parent.mkdir(parents=True, exist_ok=True)
        nuevo = not ruta.exists()
        with ruta.open("a", encoding="utf-8") as f:
            if nuevo:
                f.write(json.dumps({"formato": formato, "version": 1, "escrito_por": "catalogador",
                                    "escrito_en": _ahora(), "filas": 0}, ensure_ascii=False) + "\n")
            # ASCII puro a propósito: el Gestor lee con UTF-8 estricto, y si lee justo cuando una línea
            # está a medio escribir, un corte dentro de un carácter de varios bytes rompería la lectura
            # entera. Con \\uXXXX cualquier corte deja bytes válidos y solo una línea rota, que tolera.
            f.write(json.dumps(fila, ensure_ascii=True) + "\n")
            f.flush()
            os.fsync(f.fileno())


def motivo_sin_detalles(e: Exception) -> str:
    """Lo que el Gestor puede enseñar de un fallo: la clase de problema, nunca el texto de la excepción."""
    nombre = type(e).__name__
    if isinstance(e, OSError):
        return "no se pudo leer la foto o escribir en el intercambio; mira el registro del contenedor catalogador"
    if "anthropic" in type(e).__module__ or nombre in ("APIConnectionError", "APIStatusError", "RateLimitError"):
        return "la API de identificación no respondió o rechazó la petición; mira el registro del contenedor catalogador"
    return f"fallo del catalogador ({nombre}); mira el registro del contenedor catalogador"


def leer_hecho() -> dict:
    try:
        return json.loads(HECHO.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"peticiones": [], "aceptadas": [], "anunciadas": []}


def guardar_hecho(h: dict) -> None:
    with _cerrojo:
        HECHO.parent.mkdir(parents=True, exist_ok=True)
        parcial = HECHO.with_suffix(".parcial")
        parcial.write_text(json.dumps(h, ensure_ascii=True, indent=0), encoding="utf-8")  # ni un sustituto suelto lo rompe
        parcial.replace(HECHO)


def ficha_de_intercambio(peticion: dict, r: dict) -> dict:
    """La propuesta en la forma del contrato `de_catalogador/fichas.jsonl`."""
    fi = r.get("ficha") or {}
    datos = {}
    for campo in F.ESENCIALES:
        d = F.dato(fi, campo)
        detalle = {"autor": d.get("firma"), "editor": d.get("sello"), "censor": d.get("lectura") or d.get("sello"),
                   "tecnica": d.get("formato"), "serie": F.detalle_serie(fi), "titulo": None}[campo]
        datos[campo] = {"valor": F.valor(fi, campo) or None, "detalle": detalle, "fiabilidad": F.fiabilidad(fi, campo),
                        "nivel": F.nivel(fi, campo) or None, "como": d.get("como"), "fuentes": d.get("fuentes") or [],
                        "cajas": d.get("cajas") or [],
                        "leido_en_hoja": d.get("leido_en_hoja"),
                        "lectura": {"autor": d.get("firma"), "editor": d.get("sello"),
                                    "censor": d.get("lectura") or d.get("sello")}.get(campo)}
        if campo == "titulo":
            datos[campo]["construido"] = bool(d.get("construido"))
    return {"id_peticion": peticion["id_peticion"], "referencia": peticion.get("referencia"), **de_remesa(peticion),
            "version_catalogador": "v4",
            "modelo": r.get("modelo"), "terminado_en": _ahora(), "coste_eur": r.get("coste_eur", 0.0),
            "fases": r.get("fases"), "tipo_obra": fi.get("tipo_obra"), "datos": datos,
            "para_web": r.get("para_web") or F.para_web(fi),
            "vinculadas": [v for v in fi.get("vinculadas") or [] if isinstance(v, dict)],
            "fuentes_verificadas": r.get("fuentes_verificadas") or {}, "museos": r.get("museos") or {},
            "por_imagen": r.get("por_imagen") or [],
            "anotada": None, "error": None}


REFERENCIA, PETICION = re.compile(r"TDP-[0-9]{6}"), re.compile(r"idn-[0-9]{6}")
CORRECCION, ACEPTADA = re.compile(r"bic-[0-9]{6}"), re.compile(r"idn-[0-9]{6}:[0-9A-Za-z:.+-]{1,40}")
LARGO_COMPONENTE = 255  # bytes: lo más que admite un nombre de fichero en el NAS


def caja_limpia(caja) -> list[int] | None:
    """Una caja del Gestor, sin fiarse: cuatro valores que son enteros (no booleanos) o flotantes finitos,
    redondeados con `int()`, con 0 <= x0 < x1 <= 1000 y 0 <= y0 < y1 <= 1000 (eso descarta también un entero
    gigante). Si no cumple, nula: la entrada va sin recorte."""
    if not (isinstance(caja, list) and len(caja) == 4
            and all((isinstance(v, int) and not isinstance(v, bool)) or (isinstance(v, float) and math.isfinite(v))
                    for v in caja)):
        return None
    x0, y0, x1, y1 = (int(v) for v in caja)
    return [x0, y0, x1, y1] if 0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000 else None


def aceptada_valida(a: dict) -> bool:
    """Lo que llega en `aceptadas.jsonl`, sin fiarse, antes de escribir nada: la referencia es `TDP-` y seis
    cifras; la firma y los sellos tienen su forma, con `lectura`, `nombre` y `tipo` de texto o nulos; y
    `campos` y `campos.serie` son diccionarios. Las cajas no tiran la línea: las limpia `caja_limpia`."""
    firma, sellos, campos = a.get("firma_confirmada") or {}, a.get("sellos_confirmados") or [], a.get("campos") or {}
    return (isinstance(a.get("referencia"), str) and REFERENCIA.fullmatch(a["referencia"]) is not None
            and isinstance(firma, dict) and isinstance(sellos, list) and all(isinstance(s, dict) for s in sellos)
            and all(x.get(k) is None or isinstance(x.get(k), str) for x in (firma, *sellos) for k in ("lectura", "nombre", "tipo"))
            and isinstance(campos, dict) and isinstance(campos.get("serie") or {}, dict))


REMESA, PIEZA = re.compile(r"remesa-[0-9]{6}"), re.compile(r"[A-Za-z0-9-]{1,20}")
FOTOS_POR_PIEZA = 6  # una pieza de remesa; la petición de una obra sigue con 2
BYTES_POR_FOTO_DE_REMESA = 25 * 1024 * 1024  # los píxeles los frena Image.MAX_IMAGE_PIXELS de Pillow, que sigue puesto


def _de_su_remesa(foto: Path, carpeta: Path) -> bool:
    """CATALOGADOR 0.11.1: una foto de remesa vale si su ruta real (sin enlaces) queda dentro de la carpeta real de
    su remesa y no pasa de 25 MB; si no, es como si no estuviera."""
    try:
        return foto.resolve().is_relative_to(carpeta) and foto.stat().st_size <= BYTES_POR_FOTO_DE_REMESA
    except OSError:
        return False


def peticion_valida(p: dict) -> bool:
    """Lo que llega en `cola.jsonl`, sin fiarse: el id es `idn-` y seis cifras, el grupo es texto o nada, y cada
    imagen es una ruta relativa que no sale del almacén. Una petición es de una obra (sin `remesa`: la referencia
    `TDP-` y seis cifras, que va a nombres de fichero) o de una pieza de remesa (CATALOGADOR 0.11.0: `remesa-` y
    seis cifras, `pieza` de 1 a 20 `[A-Za-z0-9-]`, sin referencia, `imagenes_en: "intercambio"` y de 1 a 6 fotos,
    todas dentro de `para_catalogador/remesas/<remesa>/`). Una mezcla de las dos no vale."""
    imagenes = p.get("imagenes") or []
    comun = (isinstance(p.get("id_peticion"), str) and PETICION.fullmatch(p["id_peticion"]) is not None
             and isinstance(p.get("grupo"), (str, type(None))) and isinstance(imagenes, list)
             and all(isinstance(r, str) and all(not q.anchor and ".." not in q.parts  # ni C:\, ni /, ni \\servidor, ni ..
                                                and all(len(c.encode("utf-8", "surrogatepass")) <= LARGO_COMPONENTE for c in q.parts)
                                                for q in (PureWindowsPath(r), PurePosixPath(r))) for r in imagenes))
    if p.get("remesa") is None:
        return comun and isinstance(p.get("referencia"), str) and REFERENCIA.fullmatch(p["referencia"]) is not None
    remesa = p["remesa"]
    return (comun and p.get("referencia") is None and isinstance(remesa, str) and REMESA.fullmatch(remesa) is not None
            and isinstance(p.get("pieza"), str) and PIEZA.fullmatch(p["pieza"]) is not None
            and p.get("imagenes_en") == "intercambio" and 1 <= len(imagenes) <= FOTOS_POR_PIEZA
            and all(PurePosixPath(r).parts[:3] == ("para_catalogador", "remesas", remesa)
                    and len(PurePosixPath(r).parts) > 3 for r in imagenes))


def de_remesa(p: dict) -> dict:
    """Lo que una pieza de remesa añade a su línea de `fichas.jsonl` y `estado.jsonl`: `remesa`, `pieza` y, si
    vino y vale, el `nombre` que le puso la persona (saneado como la serie, D-1787). Vacío en una de obra."""
    if p.get("remesa") is None:
        return {}
    nombre = texto_limpio(p.get("nombre"), 120)
    return {"remesa": p["remesa"], "pieza": p["pieza"], **({"nombre": nombre} if nombre else {})}


def clave_de(p: dict) -> str:
    """El nombre de una petición en `resultados/servicio/`, en el registro y en la memoria de series: su
    referencia, o su `id_peticion` (ya validado) si es una pieza de remesa, que no tiene referencia."""
    return p.get("referencia") or p["id_peticion"]


def serie_conocida(p: dict) -> str | None:
    """La serie que una persona escribió en el Gestor (D-991 del Gestor), sin fiarse: texto con los espacios
    y saltos de cualquier clase juntados en uno, de 1 a 200 caracteres y sin caracteres de control ni de
    formato. Si no vale, nada: la petición sigue sin ella (D-1787)."""
    return texto_limpio(p.get("serie_conocida"), 200)


texto_limpio = biblioteca.texto_limpio  # el saneado de D-1787, uno solo para todo

#: Lo que nunca sale en una parecida de la casa, aunque el Gestor lo mandara: una referencia (escrita como
#: sea), una dirección, un correo o un teléfono. La misma regla que `_NO_VIAJA` de IDENTIFICACION (0.13.0).
NO_SALE = re.compile(r"TDP[ _-]?\d|idn-|/|https?:|www\.|@|\d{9,}", re.IGNORECASE)


def parecidas_de_la_casa(p: dict) -> list[str]:
    """Las pistas sin `url` de la petición: obras parecidas que la casa ya tiene catalogadas, solo con su artista,
    su serie y su parecido (D-2726 del Gestor, firmada por la casa el 20/11/2026). Las que traen `url` (páginas
    encontradas a mano) siguen sin salir (D-1840). Cinco como mucho, saneadas, y fuera cualquiera con una
    referencia o una dirección dentro."""
    notas = (texto_limpio(q.get("nota"), 200) for q in p.get("pistas") or []
             if isinstance(q, dict) and set(q) == {"nota"})
    return [n for n in notas if n and not NO_SALE.search(n)][:5]


def _sin_fecha(texto: str) -> str | None:
    """Un fichero del intercambio salvo el `escrito_en` de su cabecera: lo que se compara para no
    reescribir lo mismo."""
    cabecera, _, cuerpo = texto.partition("\n")
    try:
        c = json.loads(cabecera)
    except ValueError:
        return None
    c.pop("escrito_en", None)
    return json.dumps(c, sort_keys=True) + "\n" + cuerpo


#: La palabra de cada dato en la foto anotada: la misma que pinta el Gestor en su tabla.
PALABRAS = {"autor": "Autor", "titulo": "Título", "serie": "Serie", "editor": "Editor", "censor": "Censor", "tecnica": "Técnica"}


def anotar(foto: Path, linea: dict, carpeta: Path) -> str | None:
    """La primera foto con un recuadro de color y su palabra por dato. Devuelve la ruta relativa a
    `de_catalogador/`, o None si no hay recuadros o no se pudo dibujar (la ficha sale igual)."""
    marcas = [{"campo": "artista" if c == "autor" else c, "caja": caja, "etiqueta": PALABRAS[c],
               "estimada": c != "tecnica" and not d.get("leido_en_hoja")}
              for c, d in linea["datos"].items() for caja in d.get("cajas") or []]
    if not marcas:
        return None
    try:
        from imagen import anotar as dibujar
        carpeta.mkdir(parents=True, exist_ok=True)
        destino = carpeta / f"{linea['id_peticion']}.jpg"
        parcial = destino.with_suffix(".parcial")
        dibujar(foto, marcas).save(parcial, "JPEG", quality=85)
        parcial.replace(destino)
    except Exception as e:  # una foto que no se deja dibujar no tumba la propuesta
        print(f"{linea['referencia'] or linea['id_peticion']}: sin foto anotada ({type(e).__name__})", flush=True)
        return None
    return f"{carpeta.name}/{destino.name}"


class Servicio:
    def __init__(self, intercambio: Path, imagenes: Path, hasta: str | None = None, en_seco: bool = False,
                 desde: str | None = None):
        self.cola = intercambio / "para_catalogador" / "cola.jsonl"
        self.aceptadas = intercambio / "para_catalogador" / "aceptadas.jsonl"
        self.estado = intercambio / "de_catalogador" / "estado.jsonl"
        self.fichas = intercambio / "de_catalogador" / "fichas.jsonl"
        self.anotadas = intercambio / "de_catalogador" / "anotadas"
        self.correcciones = intercambio / "para_catalogador" / "biblioteca_correcciones.jsonl"
        self.biblioteca = intercambio / "de_catalogador" / "biblioteca.jsonl"
        self.intercambio, self.imagenes, self.desde, self.hasta, self.en_seco = intercambio, imagenes, desde, hasta, en_seco
        self.client = None
        self.hecho = leer_hecho()
        self.sin_miniatura: set[str] = set()  # los recortes propios que no se dejaron leer: un aviso por proceso
        self.avisadas: set[str] = set()  # las líneas sin clave que apuntar: un aviso por proceso, no uno por vuelta
        self.ultimo: dict[str, str] = {}  # el último estado que ESTE proceso escribió de cada petición
        # D-1798: la primera hoja documentada de cada (grupo, serie_conocida), para la pasada corta de sus hermanas.
        # Por las dos: el Gestor da grupo a cualquier selección de varias obras, y sin serie de grupo cada una lleva
        # la suya. Solo en memoria: si el servicio se reinicia a medio grupo, las que faltan van completas.
        self.primeras: dict[tuple, dict] = {}

    def _avisar(self, clave: str, texto: str) -> None:
        if clave not in self.avisadas:
            self.avisadas.add(clave)
            print(texto, flush=True)

    def estado_de(self, p: dict, estado: str, detalle: str = "") -> None:
        anadir(self.estado, {"id_peticion": p["id_peticion"], "referencia": p.get("referencia"), **de_remesa(p),
                             "estado": estado, "en": _ahora(), "detalle": detalle}, "estado")
        self.ultimo[p["id_peticion"]] = estado  # después: si el NAS se corta al escribir, la vuelta siguiente la escribe

    def pendientes(self) -> list[list[dict]]:
        """Las peticiones no hechas, por grupos (las de un grupo seguidas, en el orden en que se pidieron)."""
        hechas = set(self.hecho["peticiones"])
        nuevas, saltadas = [], 0
        for p in leer_jsonl(self.cola):
            clave = p.get("id_peticion") if isinstance(p.get("id_peticion"), str) else None
            if clave in hechas:
                continue
            if not peticion_valida(p):  # el aviso es fijo: no repite lo que llegó
                aviso = "cola: una petición con el id, la referencia o una imagen fuera del contrato; se salta"
                if clave is None or not PETICION.fullmatch(clave):  # sin una clave que apuntar: no se apunta
                    self._avisar(f"cola:{clave}", aviso)
                    continue
                print(aviso, flush=True)
                if not self.en_seco:
                    self.hecho["peticiones"].append(clave)
                    hechas.add(clave)
                    saltadas += 1
                continue
            nuevas.append(p)
        if saltadas:
            guardar_hecho(self.hecho)
        grupos: dict[str, list[dict]] = {}
        for p in nuevas:
            grupos.setdefault(p.get("grupo") or p["id_peticion"], []).append(p)
        return list(grupos.values())

    def una(self, p: dict) -> None:
        aplazar = fuera_de_hora(self.hasta, desde=self.desde)
        remesa = p.get("remesa") is not None  # una pieza de remesa: sus fotos están en el intercambio, y hasta 6
        base, tope = (self.intercambio, FOTOS_POR_PIEZA) if remesa else (self.imagenes, 2)
        nombre = clave_de(p)
        carpeta = (self.intercambio / "para_catalogador" / "remesas" / p["remesa"]).resolve() if remesa else None
        fotos = [] if aplazar else [base / r for r in p.get("imagenes") or [] if _existe(base / r)
                                   and (carpeta is None or _de_su_remesa(base / r, carpeta))][:tope]
        clave = (p.get("grupo"), serie_conocida(p))  # D-1798: hermanas = mismo grupo y misma serie confirmada
        if self.en_seco:  # en seco solo se dice lo que pasaría: ni estado, ni ficha, ni la petición por hecha
            corta = clave in self.primeras and clave[1]
            if clave[0] and fotos and not aplazar:  # en seco no hay API: se da por documentada la primera
                self.primeras.setdefault(clave, {})
            print(f"{nombre}: " + (f"pieza {p['pieza']} de la {p['remesa']}, fotos del intercambio; " if remesa else "")
                  + ("se aplazaría" if aplazar else "terminaría en error: sin fotos en el almacén"
                  if not fotos else f"se haría con {len(fotos)} foto(s)" + (", corta si la primera del grupo sale documentada"
                                                                         if corta else "")), flush=True)
            return
        if aplazar:  # una línea por racha, no una cada 15 s: el Gestor cuenta desde la primera (D-1785)
            if self.ultimo.get(p["id_peticion"]) != "aplazada":
                self.estado_de(p, "aplazada", horario(self.desde, self.hasta))
            return
        if not fotos:
            self.terminar(p, None, "sin fotos en el almacén")
            return
        try:
            self.estado_de(p, "leyendo", "OCR local")
            ocr = " ".join(b["texto"] for b in agente.ocr_ndl(fotos[0]))
            series = F.series_en_texto(F.leer_memoria(MEMORIA), ocr)
            # D-1798: pasada corta solo si la petición trae serie_conocida y este proceso ya documentó otra hoja
            # con la misma clave (grupo, serie_conocida)
            hermana = self.primeras.get(clave) if clave[1] else None
            self.estado_de(p, "identificando", "fase A corta: lupa, firmas y sellos de la hermana" if hermana
                           else "fase A: lupa, firmas, sellos y ukiyo-e.org")
            if self.client is None:
                self.client = agente.cliente()
            # sin medidas (una pieza de remesa puede no traerlas) van None y el agente pone «—»: no se inventan
            obra = {"referencia": p.get("referencia"), "alto_cm": p.get("alto_cm"), "ancho_cm": p.get("ancho_cm")}
            # D-1840: de la petición solo salen las fotos, las medidas, la serie conocida (D-991 del Gestor) y las
            # parecidas de la casa sin referencia (D-2726 del Gestor); las pistas con `url` se leen y no se mandan
            pedir = dict(series=series, serie_conocida=serie_conocida(p), parecidas=parecidas_de_la_casa(p))
            r = agente.catalogar(self.client, obra, fotos, hermana=hermana, **pedir)
            motivo = hermana and F.contradice(r.get("ficha"), hermana)
            if motivo:  # D-1799: algo no cuadra con la primera; se repite completa y se paga la suma
                corta = r
                self.estado_de(p, "identificando", "fase A: lupa, firmas, sellos y ukiyo-e.org")
                r = agente.catalogar(self.client, obra, fotos, **pedir)
                r["coste_eur"] = round(r.get("coste_eur", 0.0) + corta.get("coste_eur", 0.0), 4)
                r["pasada_corta"] = {"motivo": motivo, **{k: corta.get(k) for k in ("coste_eur", "duracion_s", "uso")}}
        except Exception as e:  # la petición queda en error; el Gestor puede volver a pedirla
            # Al intercambio va un motivo FIJO: el texto de una excepción puede llevar una ruta del NAS
            # o el cuerpo de un error de la API, y la ficha del Gestor lo pinta a cualquier cuenta.
            # El texto entero queda en el registro del contenedor y en resultados/servicio/.
            print(f"{nombre}: {type(e).__name__}: {e}", flush=True)
            (RAIZ / "resultados" / "servicio").mkdir(parents=True, exist_ok=True)
            (RAIZ / "resultados" / "servicio" / f"{nombre}.error.txt").write_text(f"{type(e).__name__}: {e}\n", encoding="utf-8")
            self.terminar(p, None, motivo_sin_detalles(e))
            return
        # en `obras` de la memoria va `nombre` (el id_peticion en una remesa); nunca sale a la API (D-1840)
        F.recordar_serie(MEMORIA, r.get("ficha"), nombre)
        primera = F.hermana_de(r.get("ficha"), nombre)
        if clave[0] and primera and primera["autor"]:  # sin autor publicable no hay nada que confirmar: completa
            self.primeras.setdefault(clave, primera)
        (RAIZ / "resultados" / "servicio").mkdir(parents=True, exist_ok=True)
        (RAIZ / "resultados" / "servicio" / f"{nombre}.json").write_text(json.dumps(r, ensure_ascii=False, indent=2), encoding="utf-8")
        self.terminar(p, r, None, fotos[0])

    def terminar(self, p: dict, r: dict | None, error: str | None, foto: Path | None = None) -> None:
        if error:
            anadir(self.fichas, {"id_peticion": p["id_peticion"], "referencia": p.get("referencia"), **de_remesa(p),
                                 "version_catalogador": "v4",
                                 "terminado_en": _ahora(), "datos": {}, "para_web": {}, "vinculadas": [], "error": error}, "fichas")
            self.estado_de(p, "error", error)
        else:
            linea = ficha_de_intercambio(p, r)
            if foto is not None:  # la imagen se escribe ANTES que la línea: quien lee la línea la encuentra
                linea["anotada"] = anotar(foto, linea, self.anotadas)
            anadir(self.fichas, linea, "fichas")
            self.estado_de(p, "lista", f"{r.get('coste_eur', 0):.2f} € · fases {r.get('fases')}")
        self.hecho["peticiones"].append(p["id_peticion"])
        guardar_hecho(self.hecho)
        print(f"{clave_de(p)}: {'ERROR ' + error if error else 'lista'}", flush=True)

    def aprender(self) -> int:
        """Lo que una persona aceptó pasa a la biblioteca, a la memoria de series y al conjunto de oro."""
        if self.cola.exists() and _texto_utf8(self.cola) is None:
            return 0  # sin la cola no se encuentra la foto: lo aceptado espera a que la cola se lea
        hechas = set(self.hecho["aceptadas"])
        n = saltadas = 0
        try:
            for a in leer_jsonl(self.aceptadas):
                idp, cuando = a.get("id_peticion"), a.get("aceptado_en")
                clave = f"{idp}:{cuando}" if isinstance(idp, str) and isinstance(cuando, (str, type(None))) else None
                if clave in hechas:
                    continue
                if clave is None or not ACEPTADA.fullmatch(clave):  # sin una clave que apuntar: ni se aprende ni se apunta
                    self._avisar(f"aceptadas:{clave}", "aceptadas: una línea sin un id o una fecha que apuntar; se salta")
                    continue
                try:  # todo lo de una línea, también validar y limpiar las cajas, dentro de su try
                    if self._aprender_una(a):
                        n += 1
                    else:
                        saltadas += 1
                except OSError:  # una tabla que no se lee: la vuelta falla y la siguiente lo repite
                    raise
                except Exception as e:  # una línea de datos no tumba la vuelta: se avisa y se da por hecha
                    print(f"aceptadas: una línea que no se pudo aprender ({type(e).__name__}); se da por hecha", flush=True)
                    saltadas += 1
                if not self.en_seco:
                    self.hecho["aceptadas"].append(clave)
                    hechas.add(clave)
        finally:
            if (n or saltadas) and not self.en_seco:
                guardar_hecho(self.hecho)
        return n

    def _aprender_una(self, a: dict) -> bool:
        """Una línea de `aceptadas.jsonl`. Devuelve False si no cumple el contrato y se salta."""
        if not aceptada_valida(a):  # el aviso es fijo: no repite lo que llegó
            print("aceptadas: una línea fuera del contrato; se salta", flush=True)
            return False
        firma, sellos = a.get("firma_confirmada") or {}, a.get("sellos_confirmados") or []
        if any(x.get("caja") is not None and caja_limpia(x.get("caja")) is None for x in (firma, *sellos)):
            print("aceptadas: una caja fuera del contrato; esa firma o ese sello van sin recorte", flush=True)
        def limpio(x: dict) -> dict:  # D-1840: la lectura, el nombre y el tipo vuelven a la API por la biblioteca
            return {**x, "caja": caja_limpia(x.get("caja")), "tipo": texto_limpio(x.get("tipo"), biblioteca.LARGO_LECTURA),
                    "lectura": texto_limpio(x.get("lectura"), biblioteca.LARGO_LECTURA),
                    "nombre": texto_limpio(x.get("nombre"), biblioteca.LARGO_NOMBRE)}

        a = {**a, "firma_confirmada": firma and limpio(firma), "sellos_confirmados": [limpio(s) for s in sellos]}
        if self.en_seco:
            print(f"{a['referencia']}: se aprendería lo aceptado en {a.get('id_peticion')}", flush=True)
            return True
        p = self.pedido(a.get("id_peticion")) or {}
        foto = next((self.imagenes / r for r in (p.get("imagenes") if peticion_valida(p) else None) or []
                     if _existe(self.imagenes / r)), None)
        biblioteca.desde_aceptada(a, foto)
        campos = a.get("campos") or {}
        serie = campos.get("serie") or {}
        valor = serie_conocida({"serie_conocida": serie.get("valor")})  # vuelve a la API: el saneado de D-1787
        if serie.get("estado") in ("aceptado", "corregido") and valor:
            F.recordar_serie(MEMORIA, self._ficha_confirmada(a["referencia"], campos, serie, valor), a["referencia"],
                             pisar=True)
        return True

    @staticmethod
    def _ficha_confirmada(referencia: str, campos: dict, serie: dict, valor: str) -> dict:
        """Lo que una persona confirmó, como ficha para la memoria de series. La memoria se busca por los kanji
        del cartucho y la serie se acepta en rómaji: los kanji salen de la ficha que se le propuso, solo si lo
        aceptado dice lo mismo que lo propuesto (el fichero va por obra y puede ser de otra petición). El autor y el editor, los que confirmó."""
        def confirmado(campo: str) -> str | None:
            c = campos.get(campo)
            return texto_limpio(c.get("valor"), biblioteca.LARGO_NOMBRE) \
                if isinstance(c, dict) and c.get("estado") in ("aceptado", "corregido") else None

        japones = valor
        try:
            propuesta = json.loads((RAIZ / "resultados" / "servicio" / f"{referencia}.json").read_text(encoding="utf-8"))
            fi = propuesta.get("ficha") if isinstance(propuesta, dict) else None
            if F.normalizar(valor) and F.normalizar(F.valor(fi, "serie")) == F.normalizar(valor):
                japones = texto_limpio(F.dato(fi, "serie").get("japones"), 200) or valor
        except (OSError, ValueError):
            pass  # sin la propuesta guardada, como antes: la serie tal como se aceptó
        documentado = {"nivel": "museo misma estampa", "confianza": "alta"}
        ficha = {"serie": {"japones": japones, "romaji": valor, **documentado}}  # el castellano bueno se queda
        for campo in ("autor", "editor"):
            if nombre := confirmado(campo):
                ficha[campo] = {"nombre": nombre, **documentado}
        return ficha  # la fecha confirmada no: no está en la lista de D-1768 (ADELANTE del 12/11 sin firmarla)

    def corregir_biblioteca(self) -> int:
        """Lo que una persona pidió en el Gestor con una entrada de la biblioteca: cada `id_correccion`
        una sola vez, en el orden del fichero. Devuelve cuántas se aplicaron (en seco, cuántas se harían)."""
        hechas = self.hecho.setdefault("correcciones", [])
        n = 0
        for c in leer_jsonl(self.correcciones):
            idc = c.get("id_correccion")
            if not isinstance(idc, str) or not CORRECCION.fullmatch(idc):  # sin una clave que apuntar: no se apunta
                self._avisar(f"correcciones:{idc if isinstance(idc, str) else None}",
                             "biblioteca: una corrección sin un id_correccion que apuntar; se salta")
                continue
            if idc in hechas:
                continue
            if self.en_seco:
                print(f"biblioteca: se aplicaría {idc}", flush=True)
                n += 1
                continue
            # una inválida o de una entrada desconocida se ignora y queda hecha; si una tabla no se pudo
            # leer, aplicar lanza OSError, la vuelta falla y esta corrección no queda hecha
            n += biblioteca.aplicar(c)
            hechas.append(idc)
            guardar_hecho(self.hecho)
        return n

    def publicar_biblioteca(self) -> bool:
        """La instantánea de la biblioteca, entera, y solo si cambió o no existe. Antes se resuelven las
        miniaturas: se escriben las que falten (antes que la línea que las cita) y la que no se puede hacer
        queda con `recorte` nulo, el mismo en cada vuelta, así que no fuerza a reescribir nada."""
        lineas = biblioteca.entradas()
        if not self.en_seco:
            self._miniaturas(lineas)
        cabecera = {"formato": "biblioteca", "version": 1, "escrito_por": "catalogador", "escrito_en": _ahora(),
                    "filas": len(lineas)}
        texto = "".join(json.dumps(x, ensure_ascii=True) + "\n" for x in (cabecera, *lineas))
        try:
            antes = _sin_fecha(self.biblioteca.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            antes = None
        if antes is not None and antes == _sin_fecha(texto):
            return False
        if self.en_seco:
            print(f"biblioteca: se publicarían {len(lineas)} entradas", flush=True)
            return False
        self.biblioteca.parent.mkdir(parents=True, exist_ok=True)
        parcial = self.biblioteca.with_suffix(".parcial")
        parcial.write_text(texto, encoding="ascii")
        parcial.replace(self.biblioteca)
        return True

    def _miniaturas(self, lineas: list[dict]) -> None:
        """Escribe en `de_catalogador/biblioteca/` la miniatura que falte (también la que alguien borró)."""
        fuentes = None
        for x in lineas:
            destino = self.biblioteca.parent / x["recorte"] if x["recorte"] else None
            if destino is None or destino.exists():  # el recorte de un id no cambia nunca
                continue
            if fuentes is None:
                fuentes = biblioteca.recortes()
            try:
                from imagen import miniatura

                datos = miniatura(fuentes[x["id_entrada"]])
            except Exception as e:  # un recorte propio que no se deja leer no tumba la biblioteca
                if x["id_entrada"] not in self.sin_miniatura:
                    self.sin_miniatura.add(x["id_entrada"])
                    print(f"biblioteca: {x['id_entrada']} sin miniatura ({type(e).__name__})", flush=True)
                x["recorte"] = None
                continue
            destino.parent.mkdir(parents=True, exist_ok=True)
            parcial = destino.with_suffix(".parcial")
            parcial.write_bytes(datos)
            parcial.replace(destino)

    def pedido(self, id_peticion: str | None) -> dict | None:
        return next((p for p in leer_jsonl(self.cola) if p.get("id_peticion") == id_peticion), None)

    def vuelta(self) -> int:
        if self.en_seco:  # en seco nada se da por hecho: cada vuelta empieza sin primeras, como la primera
            self.primeras.clear()
        grupos = self.pendientes()
        anunciadas = self.hecho.setdefault("anunciadas", [])
        for grupo in grupos:
            for p in grupo:
                # `en_cola` se escribe UNA vez por petición: repetirlo en cada vuelta rompía en el
                # Gestor la racha de «aplazada» y la ficha decía «hace un momento» toda la noche.
                if not self.en_seco and p["id_peticion"] not in anunciadas:
                    self.estado_de(p, "en_cola", f"grupo de {len(grupo)}")
                    anunciadas.append(p["id_peticion"])
        if grupos and not self.en_seco:
            guardar_hecho(self.hecho)
        for grupo in grupos:
            for p in grupo:
                self.una(p)
        aprendidas = self.aprender()
        self.corregir_biblioteca()
        self.publicar_biblioteca()
        return sum(len(g) for g in grupos) + aprendidas


def main(argv: list[str] | None = None) -> None:
    sys.stdout.reconfigure(encoding="utf-8")
    cargar_env()
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--intercambio", type=Path, default=Path(os.environ.get("TDP_INTERCAMBIO", r"Z:\FOTO\_intercambio")))
    p.add_argument("--imagenes", type=Path, default=Path(os.environ.get("TDP_IMAGENES", r"Z:\IMAGENES")))
    p.add_argument("--desde", metavar="HH:MM", type=hora, help="no empezar peticiones nuevas antes de esa hora")
    p.add_argument("--hasta", metavar="HH:MM", type=hora, help="no empezar peticiones nuevas a partir de esa hora")
    p.add_argument("--una-vez", action="store_true", help="atiende lo que haya y termina (para el programador de tareas)")
    p.add_argument("--en-seco", action="store_true")
    args = p.parse_args(argv)
    s = Servicio(args.intercambio, args.imagenes, args.hasta, args.en_seco, args.desde)
    print(f"cola: {s.cola} · fotos: {args.imagenes}", flush=True)
    while True:
        try:
            hechas = s.vuelta()
        except Exception as e:  # una vuelta que falla no mata el servicio: la siguiente lo vuelve a intentar
            print(f"vuelta fallida ({type(e).__name__}); se intenta otra vez en la siguiente", flush=True)
            if args.una_vez:
                sys.exit(1)
        else:
            if args.una_vez:
                print(f"{hechas} atendidas")
                return
        time.sleep(ESPERA_S)


if __name__ == "__main__":
    main()
