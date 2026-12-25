"""0.12.0: la búsqueda web sin código de por medio, el error que se guarda y la lupa con margen. Sin API: dobles."""
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as N

import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import agente  # noqa: E402
import firmas  # noqa: E402
import imagen  # noqa: E402
from test_paso_2 import _Cliente, _uso  # noqa: E402

PIDE_WEB = N(stop_reason="end_turn", usage=_uso(), content=[N(type="thinking", thinking="", signature="A"), N(
    type="text", text='```json\n{"tipo_obra": "estampa suelta", "buscar_mas": ["editor"]}\n```')])
URL = "https://collections.mfa.org/objects/1"


def _foto(tmp_path):
    ruta = tmp_path / "a.jpg"
    Image.new("RGB", (1000, 1000), "white").save(ruta)
    return ruta


def test_la_web_se_llama_directa_y_un_fallo_se_guarda_y_no_cuenta_como_leida(tmp_path, monkeypatch):
    monkeypatch.setattr(agente, "ocr_ndl", lambda ruta: [])
    fase_b = N(stop_reason="end_turn", usage=_uso(), content=[
        N(type="server_tool_use", id="s1", name="web_search", input={"query": "x"}),
        N(type="web_search_tool_result", tool_use_id="s1", content=N(error_code="max_uses_exceeded")),
        N(type="server_tool_use", id="f1", name="web_fetch", input={"url": URL}),
        N(type="web_fetch_tool_result", tool_use_id="f1", content=N(error_code="url_not_accessible")),
        N(type="text", text='```json\n{"vinculadas": [{"url": "%s"}], "buscar_mas": []}\n```' % URL)])
    cliente = _Cliente([PIDE_WEB, fase_b])
    r = agente.catalogar(cliente, {"referencia": "TDP-000001"}, [_foto(tmp_path)])
    # al añadir la web, el pensamiento de la fase A no vuelve: los modelos 5.6 lo rechazan con un 400
    assert [b.type for b in cliente.enviadas[1]["messages"][1]["content"]] == ["text"]
    web = [t for t in cliente.enviadas[1]["tools"] if t["name"].startswith("web_")]
    assert len(web) == 2 and all(t["allowed_callers"] == ["direct"] for t in web)
    assert [p["error"] for p in r["pasos"] if "error" in p] == ["max_uses_exceeded", "url_not_accessible"]
    assert r["fuentes_verificadas"] == {URL: "nunca vista"}


def test_la_lupa_deja_margen_y_no_se_sale_de_la_foto(tmp_path, monkeypatch):
    cajas = []
    recortar = imagen.recortar
    monkeypatch.setattr(imagen, "recortar", lambda ruta, caja: cajas.append(caja) or recortar(ruta, caja))
    for x0, x1 in ((650, 850), (900, 1000)):
        agente.ampliar([_foto(tmp_path)], {"imagen": 1, "x0": x0, "y0": 0, "x1": x1, "y1": 100, "mejora": "ninguna"})
    assert cajas == [(620, 0, 880, 115), (885, 0, 1000, 115)]


def test_solo_rojo_no_borra_un_sello_negro(tmp_path):
    negro, rojo = _foto(tmp_path), tmp_path / "r.jpg"
    for ruta, color in ((negro, "black"), (rojo, (200, 20, 20))):
        im = Image.new("RGB", (1000, 1000), "white")
        im.paste(color, (400, 400, 600, 600))
        im.save(ruta)
    pide = {"imagen": 1, "x0": 350, "y0": 350, "x1": 650, "y1": 650, "mejora": "solo_rojo"}
    assert [b["type"] for b in agente.ampliar([negro], pide)] == ["image", "text"]
    assert [b["type"] for b in agente.ampliar([rojo], pide)] == ["image"]


def test_un_caracter_mal_leido_no_pierde_al_artista(monkeypatch):
    fila = {"id_nombre": "n1", "nombre": "Seitei", "nombre_kanji": "省亭", "nombre_completo": "", "fechas_artista": "", "firma": "省亭"}
    otra = {**fila, "id_nombre": "n2", "nombre": "Bairei", "nombre_kanji": "楳嶺", "firma": "楳嶺"}
    monkeypatch.setattr(firmas, "_tabla", lambda: [fila, otra])
    assert [f["nombre"] for f in firmas.parecidas("省高")] == ["Seitei"]
    assert firmas.parecidas("省亭") == []  # bien leído: no hacen falta pistas


def test_una_foto_sin_texto_no_para_la_obra(tmp_path, monkeypatch):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setattr(agente, "NDL_OCR", tmp_path)
    monkeypatch.setattr(agente, "OCR_CACHE", tmp_path / "_ocr")
    foto, error = _foto(tmp_path), [b"MemoryError"]
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: N(returncode=1, stderr=error[0]))
    with pytest.raises(RuntimeError, match="MemoryError"):  # otro fallo no se toma por una foto sin texto
        agente.ocr_ndl(foto)
    error[0] = b"ZeroDivisionError: division by zero"
    assert agente.ocr_ndl(foto) == []


def test_una_foto_de_camara_se_encoge_entera_y_la_lupa_recorta_de_la_original(tmp_path, monkeypatch):
    ruta, vistos = tmp_path / "g.jpg", []
    Image.new("RGB", (4000, 6000), "white").save(ruta)
    monkeypatch.setattr(imagen, "a_bloque", lambda im, calidad=90: vistos.append(im.size) or {"type": "image"})
    agente.bloque_imagen(ruta)
    agente.ampliar([ruta], {"imagen": 1, "x0": 0, "y0": 0, "x1": 1000, "y1": 1000})
    assert vistos[0] == (1200, 1800) and max(vistos[1]) < 1900  # el borde con las coordenadas va aparte
