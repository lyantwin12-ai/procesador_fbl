import os
import json
import io
import re
import tempfile
from datetime import datetime
from fastapi import FastAPI, UploadFile, File, HTTPException
import pdfplumber
import pandas as pd
import numpy as np
import gspread
from gspread_dataframe import set_with_dataframe
from gspread_formatting import CellFormat, TextFormat, Color, format_cell_range
from google.oauth2.service_account import Credentials

app = FastAPI(title="Procesador FBL PDF - Render")

def get_gspread_client():
    creds_json = os.getenv("GOOGLE_CREDENTIALS_JSON")
    if not creds_json:
        raise ValueError("No se encontró la variable de entorno GOOGLE_CREDENTIALS_JSON")
    
    info = json.loads(creds_json)
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ]
    credentials = Credentials.from_service_account_info(info, scopes=scopes)
    return gspread.authorize(credentials)

def limpiar_a_float(valor_str):
    if not valor_str:
        return 0.0
    v = str(valor_str).strip().replace(" ", "")
    if "\\" in v:
        v = v.split("\\")[0]

    # Dejar solo dígitos, coma y punto
    v = re.sub(r'[^\d,\.]', '', v)
    if not v:
        return 0.0

    if "." in v and "," in v:
        # El último separador define cuál es el decimal
        if v.rfind(",") > v.rfind("."):
            v = v.replace(".", "").replace(",", ".")
        else:
            v = v.replace(",", "")
    elif "," in v:
        partes = v.split(",")
        if len(partes) == 2 and 1 <= len(partes[1]) <= 2:
            v = f"{partes[0]}.{partes[1]}"
        else:
            v = v.replace(",", "")
    elif "." in v:
        partes = v.split(".")
        # Si tiene múltiples puntos o termina en 3 dígitos (ej: 1.215, 3.300, 1.000), es separador de miles
        if len(partes) > 2 or (len(partes) == 2 and len(partes[1]) == 3):
            v = v.replace(".", "")
        # Si termina en 1 o 2 dígitos (ej: 87.00, 102.40), es decimal y se deja igual

    try:
        return float(v)
    except ValueError:
        return 0.0


def procesar_pdf_bytes(pdf_bytes, nombre_pdf):
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            paginas_texto = []
            tablas_paginas = []

            for pagina in pdf.pages:
                texto = pagina.extract_text()
                if texto:
                    paginas_texto.append(texto)

                tabla = pagina.extract_tables()
                if tabla:
                    tablas_paginas.extend(tabla)

            texto_completo = "\n".join(paginas_texto)
    except Exception as e:
        return None, f"Error al leer PDF: {e}"

    if not texto_completo:
        return None, "PDF vacío o inaccesible"

    # 1. DETECTAR VUELO Y FECHA
    vuelo = "SIN_VUELO"
    fecha_vuelo = datetime.now().strftime("%Y%m%d")

    vuelo_pattern = re.compile(r'\b(LA|XL|L7|M3|UC)\s*[- ]?\s*(\d+)\b', re.IGNORECASE)
    fecha_pattern = re.compile(r'(\d{2}-[A-Z]{3}-\d{2,4})', re.IGNORECASE)

    m_vuelo = vuelo_pattern.search(texto_completo)
    if m_vuelo:
        vuelo = f"{m_vuelo.group(1).upper()}{m_vuelo.group(2)}"

    m_fecha = fecha_pattern.search(texto_completo)
    if m_fecha:
        fecha_str = m_fecha.group(1)
        for fmt in ("%d-%b-%Y", "%d-%b-%y"):
            try:
                fecha_vuelo = datetime.strptime(fecha_str, fmt).strftime("%Y%m%d")
                break
            except ValueError:
                pass

    hoja_vuelo = f"{vuelo}_{fecha_vuelo}"
    es_capacity_cut = "CAPACITY CUT" in texto_completo.upper() or "DOCUMENT NUMBER" in texto_completo.upper()
    dict_registros = {}

    # 2. EXTRAER REGISTROS CON SOPORTE MULTILÍNEA Y COLUMNAS ORIG/DEST/PRODUCT
    if es_capacity_cut:
        awb_actual = None
        idx_orig_col = -1
        idx_dest_col = -1
        idx_prod_col = -1
        idx_pcs_col = -1
        idx_weight_col = -1
        len_encabezado = 0

        def es_celda_numerica(texto):
            t = str(texto).strip()
            return bool(t) and bool(re.fullmatch(r'[\d\.,\s\\]+', t))

        def es_codigo_iata(texto):
            t = str(texto).strip().upper()
            return bool(re.fullmatch(r'[A-Z]{3}', t))

        def extraer_por_patron(fila_l, idx_awb):
            """
            Respaldo inteligente para tablas/hojas con diferente número de columnas.
            Busca de derecha a izquierda:
            - Últimos números puros: [PCS, PESO, ChW] o [PCS, PESO]
            - 2 celdas de 3 letras mayúsculas (IATA) antes de PCS: [ORIG, DEST]
            """
            orig_p, dest_p, prod_p = "", "", ""
            pcs_p, peso_p = 0, 0.0

            # Buscar índices de celdas estrictamente numéricas después de la prioridad
            inicio_busqueda = idx_awb + 3
            indices_num = [
                i for i in range(inicio_busqueda, len(fila_l))
                if es_celda_numerica(fila_l[i])
            ]

            idx_pcs_encontrado = -1
            if len(indices_num) >= 3:
                # Típicamente los últimos 3 números son: PCS, WEIGHT, ChW
                idx_pcs_encontrado = indices_num[-3]
                pcs_p = int(limpiar_a_float(fila_l[indices_num[-3]]))
                peso_p = limpiar_a_float(fila_l[indices_num[-2]])
            elif len(indices_num) == 2:
                # Si no hay ChW: PCS, WEIGHT
                idx_pcs_encontrado = indices_num[-2]
                pcs_p = int(limpiar_a_float(fila_l[indices_num[-2]]))
                peso_p = limpiar_a_float(fila_l[indices_num[-1]])

            # Buscar ORIG y DEST (códigos IATA de 3 letras) antes de PCS
            limite_iata = idx_pcs_encontrado if idx_pcs_encontrado != -1 else len(fila_l)
            iatas = [
                fila_l[i].strip().upper()
                for i in range(inicio_busqueda, limite_iata)
                if es_codigo_iata(fila_l[i])
            ]
            if len(iatas) >= 2:
                orig_p, dest_p = iatas[-2], iatas[-1]
            elif len(iatas) == 1:
                dest_p = iatas[-1]

            # Buscar PRODUCT por palabras clave típicas de carga
            for i in range(inicio_busqueda, limite_iata):
                val = fila_l[i].upper()
                if any(k in val for k in ("STD ", "EXP ", "BASIC", "ALLOC", "PHARMA", "FRESH", "COURIER")):
                    prod_p = fila_l[i].strip()
                    break

            return orig_p, dest_p, prod_p, pcs_p, peso_p

        for tabla in tablas_paginas:
            # 1. Detectar encabezados (si esta tabla los tiene)
            for fila in tabla:
                fila_l = [re.sub(r'\s+', ' ', c).strip() if c else "" for c in fila]
                temp_orig = temp_dest = temp_prod = temp_pcs = temp_weight = -1
                for idx, celda in enumerate(fila_l):
                    celda_upper = re.sub(r'-\s+', '', celda.upper())
                    if ("AWB ORIGIN" in celda_upper or celda_upper == "ORIGIN") and temp_orig == -1:
                        temp_orig = idx
                    elif ("AWB DESTINAT" in celda_upper or "DESTINATION" in celda_upper) and temp_dest == -1:
                        temp_dest = idx
                    elif ("PRODUCT" in celda_upper or re.search(r'\bCRI\b', celda_upper)) and temp_prod == -1:
                        temp_prod = idx
                    elif ("PIECES BOOKED" in celda_upper or "PCS BOOKED" in celda_upper) and temp_pcs == -1:
                        temp_pcs = idx
                    elif ("WEIGHT BOOKED" in celda_upper or "WT BOOKED" in celda_upper) and temp_weight == -1:
                        if "CHW" not in celda_upper and "CHARGEABLE" not in celda_upper:
                            temp_weight = idx

                # Si esta fila tiene al menos PCS y WEIGHT, la tomamos como el encabezado activo
                if temp_pcs != -1 and temp_weight != -1:
                    idx_orig_col = temp_orig if temp_orig != -1 else idx_orig_col
                    idx_dest_col = temp_dest if temp_dest != -1 else idx_dest_col
                    idx_prod_col = temp_prod if temp_prod != -1 else idx_prod_col
                    idx_pcs_col = temp_pcs
                    idx_weight_col = temp_weight
                    len_encabezado = len(fila_l)

            # 2. Extraer filas de datos
            for fila in tabla:
                fila_l = [c.replace('\n', ' ').strip() if c else "" for c in fila]

                idx_awb = -1
                for i in range(min(4, len(fila_l) - 1)):
                    if re.fullmatch(r'\d{3}', fila_l[i]) and re.fullmatch(r'\d{8}', fila_l[i + 1]):
                        idx_awb = i
                        break

                if idx_awb != -1:
                    awb_actual = f"{fila_l[idx_awb]}-{fila_l[idx_awb + 1]}"
                    prioridad = 1
                    if idx_awb + 2 < len(fila_l) and fila_l[idx_awb + 2].isdigit():
                        prioridad = int(fila_l[idx_awb + 2])

                    # Verificar si el número de columnas coincide con el encabezado inicial
                    mismo_ancho = (len_encabezado > 0 and len(fila_l) == len_encabezado)

                    if mismo_ancho:
                        orig = fila_l[idx_orig_col].upper()[:3] if (0 <= idx_orig_col < len(fila_l)) else ""
                        dest = fila_l[idx_dest_col].upper()[:3] if (0 <= idx_dest_col < len(fila_l)) else ""
                        producto = fila_l[idx_prod_col].strip() if (0 <= idx_prod_col < len(fila_l)) else ""
                        pcs = int(limpiar_a_float(fila_l[idx_pcs_col])) if (0 <= idx_pcs_col < len(fila_l) and es_celda_numerica(fila_l[idx_pcs_col])) else 0
                        peso = limpiar_a_float(fila_l[idx_weight_col]) if (0 <= idx_weight_col < len(fila_l) and es_celda_numerica(fila_l[idx_weight_col])) else 0.0

                        # Si alguna columna clave no calza (ej. ORIG/DEST no son 3 letras), corregimos con patrón
                        if not es_codigo_iata(orig) or not es_codigo_iata(dest) or (pcs == 0 and peso == 0.0):
                            orig_p, dest_p, prod_p, pcs_p, peso_p = extraer_por_patron(fila_l, idx_awb)
                            if not es_codigo_iata(orig) and orig_p:
                                orig = orig_p
                            if not es_codigo_iata(dest) and dest_p:
                                dest = dest_p
                            if not producto and prod_p:
                                producto = prod_p
                            if pcs == 0 and peso == 0.0:
                                pcs, peso = pcs_p, peso_p
                    else:
                        # Hoja/tabla con diferente número de columnas: detección directa por patrón
                        orig, dest, producto, pcs, peso = extraer_por_patron(fila_l, idx_awb)

                    if awb_actual not in dict_registros:
                        dict_registros[awb_actual] = [orig, dest, producto, prioridad, pcs, peso]
                    else:
                        if orig and not dict_registros[awb_actual][0]:
                            dict_registros[awb_actual][0] = orig
                        if dest and not dict_registros[awb_actual][1]:
                            dict_registros[awb_actual][1] = dest
                        if producto and not dict_registros[awb_actual][2]:
                            dict_registros[awb_actual][2] = producto
                        dict_registros[awb_actual][4] += pcs
                        dict_registros[awb_actual][5] += peso

                elif awb_actual is not None:
                    # Fila de continuación de la misma AWB
                    pcs_extra = 0
                    peso_extra = 0.0
                    if len_encabezado > 0 and len(fila_l) == len_encabezado:
                        if 0 <= idx_pcs_col < len(fila_l) and es_celda_numerica(fila_l[idx_pcs_col]):
                            pcs_extra = int(limpiar_a_float(fila_l[idx_pcs_col]))
                        if 0 <= idx_weight_col < len(fila_l) and es_celda_numerica(fila_l[idx_weight_col]):
                            peso_extra = limpiar_a_float(fila_l[idx_weight_col])
                    else:
                        _, _, _, pcs_extra, peso_extra = extraer_por_patron(fila_l, -1)

                    if pcs_extra > 0 or peso_extra > 0:
                        dict_registros[awb_actual][4] += pcs_extra
                        dict_registros[awb_actual][5] += peso_extra
    else:
        lineas = texto_completo.splitlines()
        for linea in lineas:
            linea_clean = linea.strip()
            if re.match(r'^\d{3}-\d{8}', linea_clean):
                tokens = linea_clean.split()
                awb = tokens[0]
                orig = ""
                dest = ""
                producto = ""
                prioridad = 1
                pcs = 0
                peso = 0.0

                # Detectar ORIG y DEST en formato AAA-BBB o token AAA antes/después del AWB
                m_ruta = re.search(r'\b([A-Z]{3})\s*-\s*([A-Z]{3})\b', linea_clean)
                if m_ruta:
                    orig, dest = m_ruta.group(1), m_ruta.group(2)
                elif len(tokens) > 2 and re.fullmatch(r'[A-Z]{6}', tokens[1]):
                    orig, dest = tokens[1][:3], tokens[1][3:]

                idx_hk = next((i for i, t in enumerate(tokens) if t in ("HK", "WL", "BK")), None)
                if idx_hk is not None and idx_hk >= 3:
                    peso = limpiar_a_float(tokens[idx_hk - 2])
                    pcs = int(limpiar_a_float(tokens[idx_hk - 3]))
                    if idx_hk + 1 < len(tokens):
                        producto = tokens[idx_hk + 1]

                for i in range(1, len(tokens)):
                    if re.fullmatch(r'\d{1,2}', tokens[i]):
                        val_prio = int(tokens[i])
                        if 1 <= val_prio <= 99:
                            prioridad = val_prio
                            break

                dict_registros[awb] = [orig, dest, producto, prioridad, pcs, peso]

    registros_finales = [[awb] + datos for awb, datos in dict_registros.items()]
    if not registros_finales:
        return None, "No se encontraron AWBs válidos en el PDF."

    df_vuelo = pd.DataFrame(
        registros_finales,
        columns=["AWB", "ORIG", "DEST", "PRODUCT", "P", "PCS", "PESO"]
    )

    df_vuelo["P"] = pd.to_numeric(df_vuelo["P"], errors="coerce").fillna(1).astype(int)
    df_vuelo["PCS"] = pd.to_numeric(df_vuelo["PCS"], errors="coerce").fillna(0).astype(int)
    df_vuelo["PESO"] = pd.to_numeric(df_vuelo["PESO"], errors="coerce").fillna(0.0).astype(float)

    return {
        "df": df_vuelo,
        "nombre_pdf": nombre_pdf,
        "vuelo": vuelo,
        "fecha_vuelo": fecha_vuelo,
        "hoja_vuelo": hoja_vuelo
    }, None

def guardar_resultados(sh, resultado):
    df_vuelo = resultado['df']
    nombre_pdf = resultado['nombre_pdf']
    vuelo = resultado['vuelo']
    fecha_vuelo = resultado['fecha_vuelo']
    hoja_vuelo = resultado['hoja_vuelo']

    # Asegurar hojas base
    for nombre in ["CONTROL_FBL", "BOOKING_HISTORICO"]:
        try:
            sh.worksheet(nombre)
        except Exception:
            sh.add_worksheet(title=nombre, rows=1000, cols=30)

    ws_control = sh.worksheet("CONTROL_FBL")
    ws_hist = sh.worksheet("BOOKING_HISTORICO")

    if ws_control.acell("A1").value is None:
        ws_control.update(range_name="A1:F1", values=[["ARCHIVO", "VUELO", "FECHA_VUELO", "AWBS", "PESO_TOTAL", "FECHA_PROCESO"]])

    if ws_hist.acell("A1").value is None:
        ws_hist.update(range_name="A1:J1", values=[["VUELO", "FECHA_VUELO", "ARCHIVO", "AWB", "ORIG", "DEST", "PRODUCT", "P", "PCS", "PESO"]])

    # Estadísticas
    total_awb = len(df_vuelo)
    peso_total = float(df_vuelo['PESO'].sum())

    stats = df_vuelo.groupby('P').agg(
        AWBS=('AWB', 'count'),
        PESO=('PESO', 'sum')
    ).reset_index()

    peso_p1 = float(stats.loc[stats['P'] == 1, 'PESO'].sum()) if 1 in stats['P'].values else 0
    peso_p2 = float(stats.loc[stats['P'] == 2, 'PESO'].sum()) if 2 in stats['P'].values else 0
    peso_p3 = float(stats.loc[stats['P'] == 3, 'PESO'].sum()) if 3 in stats['P'].values else 0

    awb_p1 = int(stats.loc[stats['P'] == 1, 'AWBS'].sum()) if 1 in stats['P'].values else 0
    awb_p2 = int(stats.loc[stats['P'] == 2, 'AWBS'].sum()) if 2 in stats['P'].values else 0
    awb_p3 = int(stats.loc[stats['P'] == 3, 'AWBS'].sum()) if 3 in stats['P'].values else 0

    peso_p1_p2 = peso_p1 + peso_p2
    awb_p1_p2 = awb_p1 + awb_p2

    pct_p1 = round((peso_p1 / peso_total * 100), 2) if peso_total else 0
    pct_p2 = round((peso_p2 / peso_total * 100), 2) if peso_total else 0
    pct_p3 = round((peso_p3 / peso_total * 100), 2) if peso_total else 0
    pct_p1_p2 = round((peso_p1_p2 / peso_total * 100), 2) if peso_total else 0

    # Crear hoja del vuelo
    hoja_nombre = hoja_vuelo[:31]
    try:
        ws_vuelo = sh.worksheet(hoja_nombre)
    except Exception:
        ws_vuelo = sh.add_worksheet(title=hoja_nombre, rows=1000, cols=20)

    ws_vuelo.clear()

    resumen_data = [
        ["VUELO", vuelo],
        ["FECHA", fecha_vuelo],
        ["AWBS", int(total_awb)],
        ["PESO TOTAL", round(peso_total, 2)],
        [],
        ["PRIORIDAD", "AWBS", "PESO", "% PESO"],
        ["P1", int(awb_p1), round(peso_p1, 2), pct_p1],
        ["P2", int(awb_p2), round(peso_p2, 2), pct_p2],
        ["P3", int(awb_p3), round(peso_p3, 2), pct_p3],
        ["P1+P2", int(awb_p1_p2), round(peso_p1_p2, 2), pct_p1_p2],
        ["TOTAL", int(total_awb), round(peso_total, 2), 100.0]
    ]

    ws_vuelo.update(range_name="A1:D11", values=resumen_data)

    set_with_dataframe(ws_vuelo, df_vuelo, row=13, include_index=False)

    # Formato visual optimizado mediante un único batch_update
    if len(df_vuelo) > 0:
        format_cell_range(ws_vuelo, "A1:B4", CellFormat(textFormat=TextFormat(bold=True, fontSize=12)))

        gris = CellFormat(backgroundColor=Color(0.90, 0.90, 0.90), textFormat=TextFormat(bold=True))
        rojo = CellFormat(backgroundColor=Color(1, 0.85, 0.85))
        amarillo = CellFormat(backgroundColor=Color(1, 1, 0.80))
        verde = CellFormat(backgroundColor=Color(0.85, 1, 0.85))

        format_cell_range(ws_vuelo, "A6:D6", gris)
        format_cell_range(ws_vuelo, "A7:D7", rojo)
        format_cell_range(ws_vuelo, "A8:D8", amarillo)
        format_cell_range(ws_vuelo, "A9:D9", verde)
        format_cell_range(ws_vuelo, "A10:D10", gris)
        format_cell_range(ws_vuelo, "A11:D11", gris)
        format_cell_range(ws_vuelo, "A13:G13", gris)

        # Construir solicitudes batchUpdate para colorear todas las filas por prioridad
        requests = []
        for idx, prioridad in enumerate(df_vuelo['P'].values):
            fila_index = 13 + idx  # Índice base 0 de filas en Google Sheets API (Fila 14 = index 13)
            
            color_bg = None
            if prioridad == 1:
                color_bg = {"red": 1.0, "green": 0.85, "blue": 0.85}
            elif prioridad == 2:
                color_bg = {"red": 1.0, "green": 1.0, "blue": 0.80}
            elif prioridad == 3:
                color_bg = {"red": 0.85, "green": 1.0, "blue": 0.85}

            if color_bg:
                requests.append({
                    "repeatCell": {
                        "range": {
                            "sheetId": ws_vuelo.id,
                            "startRowIndex": fila_index,
                            "endRowIndex": fila_index + 1,
                            "startColumnIndex": 0,
                            "endColumnIndex": 7
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": color_bg
                            }
                        },
                        "fields": "userEnteredFormat.backgroundColor"
                    }
                })

        # Congelar la fila de encabezados
        ws_vuelo.freeze(rows=13)

        # Incluir autoajuste de columnas y ejecutar todo en UNA SOLA llamada a la API
        requests.append({
            "autoResizeDimensions": {
                "dimensions": {
                    "sheetId": ws_vuelo.id,
                    "dimension": "COLUMNS",
                    "startIndex": 0,
                    "endIndex": 7
                }
            }
        })

        sh.batch_update({"requests": requests})
        
    # Actualizar Histórico
    df_hist = df_vuelo.copy()
    df_hist.insert(0, "ARCHIVO", nombre_pdf)
    df_hist.insert(0, "FECHA_VUELO", fecha_vuelo)
    df_hist.insert(0, "VUELO", vuelo)

    hist_values = df_hist.values.tolist()
    if len(ws_hist.get_all_values()) <= 1:
        set_with_dataframe(ws_hist, df_hist, include_index=False)
    else:
        ws_hist.append_rows(hist_values)

    # Control FBL
    ws_control.append_row([
        nombre_pdf,
        vuelo,
        fecha_vuelo,
        int(total_awb),
        round(peso_total, 2),
        datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ])

    return hoja_vuelo, total_awb

@app.get("/")
def read_root():
    return {"status": "ok", "message": "Servidor de procesamiento FBL activo"}

@app.post("/process-pdf")
async def process_pdf(
    spreadsheet_id: str,
    file: UploadFile = File(...)
):
    try:
        pdf_bytes = await file.read()
        nombre_pdf = file.filename or "corte.pdf"

        resultado, error = procesar_pdf_bytes(pdf_bytes, nombre_pdf)
        if error:
            raise HTTPException(status_code=400, detail=error)

        gc = get_gspread_client()
        sh = gc.open_by_key(spreadsheet_id)

        hoja, awbs = guardar_resultados(sh, resultado)

        return {
            "status": "success",
            "message": f"Vuelo {resultado['vuelo']} ({resultado['fecha_vuelo']}) procesado correctamente. Hoja '{hoja}' generada con {awbs} AWBs.",
            "hoja": hoja
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))