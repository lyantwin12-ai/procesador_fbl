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
            # Solo dígitos, espacios, puntos, comas y opcionalmente \ o /
            return bool(t) and bool(re.fullmatch(r'[\d\.,\s\\]+', t))

        for tabla in tablas_paginas:
            for fila in tabla:
                fila_l = [re.sub(r'\s+', ' ', c).strip() if c else "" for c in fila]
                encontro_header = False
                for idx, celda in enumerate(fila_l):
                    celda_upper = re.sub(r'-\s+', '', celda.upper())
                    if ("AWB ORIGIN" in celda_upper or celda_upper == "ORIGIN") and idx_orig_col == -1:
                        idx_orig_col = idx
                        encontro_header = True
                    elif ("AWB DESTINAT" in celda_upper or "DESTINATION" in celda_upper) and idx_dest_col == -1:
                        idx_dest_col = idx
                        encontro_header = True
                    elif ("PRODUCT" in celda_upper or re.search(r'\bCRI\b', celda_upper)) and idx_prod_col == -1:
                        idx_prod_col = idx
                        encontro_header = True
                    elif ("PIECES BOOKED" in celda_upper or "PCS BOOKED" in celda_upper) and idx_pcs_col == -1:
                        idx_pcs_col = idx
                        encontro_header = True
                    elif ("WEIGHT BOOKED" in celda_upper or "WT BOOKED" in celda_upper) and idx_weight_col == -1:
                        if "CHW" not in celda_upper and "CHARGEABLE" not in celda_upper:
                            idx_weight_col = idx
                            encontro_header = True
                if encontro_header and len_encabezado == 0:
                    len_encabezado = len(fila_l)

            for fila in tabla:
                fila_l = [c.replace('\n', ' ').strip() if c else "" for c in fila]

                # Si la tabla de continuación tiene menos columnas que el encabezado,
                # ajustamos el desplazamiento (delta = 0 cuando tienen el mismo número de columnas)
                delta = (len_encabezado - len(fila_l)) if (len_encabezado > 0 and len(fila_l) < len_encabezado) else 0
                c_orig = idx_orig_col - delta if idx_orig_col != -1 else -1
                c_dest = idx_dest_col - delta if idx_dest_col != -1 else -1
                c_prod = idx_prod_col - delta if idx_prod_col != -1 else -1
                c_pcs = idx_pcs_col - delta if idx_pcs_col != -1 else -1
                c_weight = idx_weight_col - delta if idx_weight_col != -1 else -1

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

                    orig = fila_l[c_orig].upper()[:3] if (0 <= c_orig < len(fila_l)) else ""
                    dest = fila_l[c_dest].upper()[:3] if (0 <= c_dest < len(fila_l)) else ""
                    producto = fila_l[c_prod].strip() if (0 <= c_prod < len(fila_l)) else ""

                    pcs = 0
                    peso = 0.0

                    if 0 <= c_pcs < len(fila_l) and es_celda_numerica(fila_l[c_pcs]):
                        pcs = int(limpiar_a_float(fila_l[c_pcs]))

                    if 0 <= c_weight < len(fila_l) and es_celda_numerica(fila_l[c_weight]):
                        peso = limpiar_a_float(fila_l[c_weight])

                    # Respaldo solo con celdas estrictamente numéricas (evita Dimensions y Shipment remarks)
                    if pcs == 0 and peso == 0.0:
                        nums = [
                            limpiar_a_float(elem)
                            for elem in fila_l[idx_awb + 3:]
                            if es_celda_numerica(elem) and limpiar_a_float(elem) > 0
                        ]
                        if len(nums) >= 2:
                            pcs = int(nums[0])
                            peso = nums[1]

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
                    pcs_extra = 0
                    peso_extra = 0.0

                    if 0 <= c_pcs < len(fila_l) and es_celda_numerica(fila_l[c_pcs]):
                        pcs_extra = int(limpiar_a_float(fila_l[c_pcs]))

                    if 0 <= c_weight < len(fila_l) and es_celda_numerica(fila_l[c_weight]):
                        peso_extra = limpiar_a_float(fila_l[c_weight])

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