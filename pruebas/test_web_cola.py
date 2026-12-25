"""La cola de la web: la firma es la del plugin, la propuesta lleva solo lo que se sostiene y un fallo no para la cola."""
import subprocess
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import web  # noqa: E402

PURO = Path(__file__).resolve().parents[2] / "GESTOR_TDP" / "tienda" / "tdp-identificar" / "puro.php"


def test_la_firma_es_la_misma_que_calcula_el_plugin():
    mia = web.firma("k" * 40, "post", "/tdp-identificar/v1/cola/7/resultado", "1000", b'{"a":1}')
    if not PURO.exists():
        pytest.skip("el plugin no está al lado: la firma se compara en GESTOR_TDP")
    php = subprocess.run(["php", "-r", f"require '{PURO}'; echo tdp_identificar_firma(str_repeat('k',40),'POST',"
                          "'/tdp-identificar/v1/cola/7/resultado','1000','{\"a\":1}');"], capture_output=True, text=True, check=True)
    assert mia == php.stdout and len(mia) == 64


def test_la_propuesta_lleva_solo_lo_que_se_sostiene():
    ficha = {
        "autor": {"nombre": "Utagawa Yoshitora", "nivel": "museo misma estampa", "confianza": "alta", "como": "firma y ficha",
                  "fuentes": ["https://museo.example/1", "https://nunca.example/2"], "cajas": [[800, 600, 880, 750]]},
        "titulo": {"castellano": "Guerrero a caballo", "construido": True, "nivel": "construido", "confianza": "alta"},
        "serie": {"romaji": "Dai Nihon rokujūyoshō", "nivel": "otra lámina documentada", "confianza": "alta"},
        "editor": {"nombre": "Maruya", "nivel": "hipótesis", "confianza": "alta"},
        "censor": {"fecha_desde": 1866, "fecha_hasta": 1866, "nivel": "lectura cotejada", "confianza": "media"},
    }
    p = web.propuesta(ficha, {"https://museo.example/1": "abierta", "https://nunca.example/2": "nunca vista"})
    assert list(p) == ["artista", "serie", "fecha"]  # ni el título inventado ni el editor por hipótesis
    assert p["artista"] == {"valor": "Utagawa Yoshitora", "seguridad": "alta", "nivel": "confirmado", "como": "firma y ficha",
                            "fuentes": ["https://museo.example/1"], "recorte": [800, 600, 880, 750]}
    assert p["serie"]["nivel"] == "probable" and p["fecha"]["valor"] == "1866" and p["fecha"]["seguridad"] == "media"
    assert web.propuesta(None) == {}


def test_un_fallo_no_para_la_cola_y_la_ya_tomada_se_salta(tmp_path, monkeypatch):
    class Doble:
        url, dicho = "https://tienda.example/wp-json/tdp-identificar/v1", []

        def pedir(self, metodo, ruta, cuerpo=None):
            self.dicho.append((ruta, cuerpo))
            if ruta == "/cola":
                return {"pendientes": [{"peticion": n, "obra": 10 + n, "foto": "https://tienda.example/f.jpg"} for n in (1, 2, 3)]}
            if ruta == "/cola/1/tomar":
                raise urllib.error.HTTPError(ruta, 409, "ya tomada", None, None)
            return {}

    monkeypatch.setattr(web, "bajar_foto", lambda url, destino, sitio: destino / "foto.jpg")

    def catalogar(obra, fotos, serie):
        if obra["referencia"] == "web-12":
            raise RuntimeError("la API no contesta")
        return {"ficha": {"autor": {"nombre": "Hokusai", "nivel": "lectura cotejada", "confianza": "alta"}}, "coste_eur": 0.2, "modelo": "m"}

    assert web.pasada(Doble(), catalogar) == 0.2
    resultados = {r: c for r, c in Doble.dicho if r.endswith("/resultado")}
    assert list(resultados) == ["/cola/2/resultado", "/cola/3/resultado"]
    assert "fallo" in resultados["/cola/2/resultado"] and "RuntimeError" in resultados["/cola/2/resultado"]["fallo"]
    assert resultados["/cola/3/resultado"]["propuesta"]["artista"]["valor"] == "Hokusai"


def test_la_foto_solo_se_baja_del_sitio_de_la_tienda(tmp_path):
    with pytest.raises(ValueError, match="no es del sitio"):
        web.bajar_foto("https://otro.example/f.jpg", tmp_path, "https://tienda.example/wp-json/tdp-identificar/v1")
