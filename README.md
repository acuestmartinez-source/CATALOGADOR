# CATALOGADOR

Identifica estampas japonesas del Gestor de Taller del Prado desde su foto y prepara lo publicable
en la web: autor, título (construido si no lo hay), serie, editor, censor y fecha, y técnica, con
cómo se identificó cada dato, de qué fuente sale y con qué fiabilidad, y las obras vinculadas.

- Estado actual y cómo usarlo: `docs/05_version_depurada.md`.
- Integración con el Gestor (contrato de intercambio, servicio, contenedor, base propia): `docs/06_integracion_con_el_gestor.md`.
- Despliegue en el NAS, contenedor propio: `docs/07_despliegue_en_el_nas.md`.
- La biblioteca de firmas y sellos (identidad, correcciones del Gestor, publicación): `docs/08_biblioteca.md`.
- Los pasos del programa de identificación: `docs/09_paso_2.md` (0.5.0) y `docs/10_paso_3.md` (0.6.0, la pasada corta de las hermanas;
  0.6.1, D-1840: hacia la API no sale ninguna referencia, ni las pistas de la petición, ni los
  metadatos de las fotos; las medidas solo si son un número, y lo que se aprende de una persona,
  saneado).
- 0.6.2, D-1842: la confianza del modelo baja la fiabilidad que se publica y nunca la sube (`docs/05_version_depurada.md`).
- 0.6.3, D-1843 y D-1844: la memoria de series aprende lo que confirma una persona; la biblioteca sale saneada y `catalogar` ya no lee pistas (`docs/10_paso_3.md`).
- 0.7.0, D-1845: cada «misma estampa» de ukiyo-e.org se comprueba con la foto, con OpenCV y en local (`docs/12_verificacion_visual.md`).
- 0.8.0, CT-06 (16/11/2026, aprobada y desplegada con el sí de la casa): los recuadros de firma, título, serie y sellos se anclan a lo que el OCR local lee en la hoja (`leido_en_hoja`); lo no comprobado se pinta a trazos; `museos` da la ficha del museo detrás de cada ficha de ukiyo-e.org, solo desde la caché (`anclar.py`).
- 0.9.0, CT-08 (17/11/2026, desplegada con el sí de la casa): `museos.py` baja despacio las estampas de dominio público de Met, Cleveland, Rijksmuseum y AIC; `indice.py` las indexa con DINOv2-small (ONNX, CPU) y busca por la foto de la obra, con la comprobación geométrica de siempre y un umbral de «dudosa» propio (100 puntos). Medido: 113 de 120 estampas del índice, fotografiadas peor, salen las primeras; en las 161 de la prueba ciega solo 2 están en lo bajado (falta AIC).
- 0.11.0 (26/11/2026): el servicio atiende también **remesas**, piezas sueltas que la casa sube desde el Gestor sin obra dada de alta: de 1 a 6 fotos en `para_catalogador/remesas/<remesa>/` del intercambio, sin referencia; la ficha sale con `referencia` nula, `remesa` y `pieza` (`docs/06_integracion_con_el_gestor.md`).
- 0.11.1 (26/11/2026): las fotos de una remesa solo se leen si su ruta real (sin enlaces) queda dentro de la carpeta de su remesa y no pasan de 25 MB (los píxeles los frena Pillow); el OCR de cada foto de remesa trabaja en su propia carpeta temporal, y una clave de caché de más de 255 bytes se acorta con un hash.
- 0.12.0 (24/12/2026, sin desplegar): la búsqueda web se llama directa (`allowed_callers`), sin el código intermedio que gastaba las cuatro búsquedas sin leer nada; cada error web queda en `pasos` y una página que no se abrió no cuenta como «abierta»; la lupa añade un margen del 15 % por lado, trae en el borde las coordenadas de la foto y no aplica «solo_rojo» donde no hay rojo; `buscar_firma` ofrece los nombres que se diferencian de lo leído en un carácter; una foto sin nada de texto ya no para la obra; admite fotos grandes de cámara (el modelo ve la foto a 1800 px y la lupa recorta de la original) y los modelos 5.6; el prompt pide un recorte por sello.
- 0.13.0 (25/12/2026, sin desplegar): `web.py`, la cola de la web. El catalogador pregunta al plugin «TDP · Identificar» (GESTOR_TDP, `tienda/tdp-identificar`) qué estampas hay pendientes y devuelve la propuesta, firmada; la clave de Claude nunca está en la web. Con Opus 5.6 y sin búsqueda web, como en las tandas del 25/12.
- Análisis crítico, fuentes y vínculos SKU: `docs/04_analisis_critico.md`.
- Historia: `docs/00` (estudio), `01` (piloto), `02` (v2 y decisiones P-11 a P-25), `03` (resultados v2).

## Puesta en marcha

Python 3.12 en `./.venv`:

```bash
py -3.12 -m venv .venv
```

```bash
./.venv/Scripts/python.exe -m pip install -r requirements.txt
```

Copiar `.env.ejemplo` a `.env` y poner `ANTHROPIC_API_KEY`. El OCR de japonés antiguo
(NDL古典籍OCR-Lite) va aparte, en `C:\dev\ndlkotenocr-lite` con su propio `.venv` (o `TDP_NDL_OCR`).
Las bases de firmas y sellos se rehacen con `python firmas.py construir` y `python sellos.py construir`.
El Gestor y `Z:\IMAGENES` se abren en solo lectura; nada se escribe en la tienda.

## Órdenes

```bash
./.venv/Scripts/python.exe -m pytest pruebas -q
```

```bash
./.venv/Scripts/python.exe catalogador.py catalogar --en-seco
```

```bash
./.venv/Scripts/python.exe catalogador.py catalogar --lista piloto/sin_identificar.csv --hasta 13:00
```

```bash
./.venv/Scripts/python.exe catalogador.py exportar
```

```bash
./.venv/Scripts/python.exe revision.py
```

Como servicio auxiliar del Gestor (vigila `_intercambio/para_catalogador/cola.jsonl` y responde por ficheros):

```bash
./.venv/Scripts/python.exe servicio.py --intercambio "Z:\FOTO\_intercambio" --hasta 13:00
```

Una estampa suelta, con tus fotos (y, si la encontraste a mano en ukiyo-e.org, su enlace):

```bash
./.venv/Scripts/python.exe catalogador.py identificar hoja.jpg firma.jpg --medidas 35x24.4 --pista https://ukiyo-e.org/image/...
```

La búsqueda por imagen de ukiyo-e.org la hace una persona (su robots.txt la prohíbe a los
programas). Su enlace solo se pasa con `identificar --pista`, fuera del Gestor: `catalogar` no lee
pistas desde la 0.6.3 (D-1844, D-991).
`resultados/` y `datos/` están fuera de git.
