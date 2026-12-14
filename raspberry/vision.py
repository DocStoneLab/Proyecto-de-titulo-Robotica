"""
vision.py - Captura continua de cámara USB y detección de objetivo con servidor YOLO remoto.
"""

import time

import cv2
import requests

import config
from estado import EstadoRobot, EstadoSistema
from hardware import actualizar_estado_servidor, test_servidor_yolo
from navegacion import activar_aviso_en_circuito


def hilo_captura_camara(estado: EstadoRobot):
    """Lee la cámara continuamente y deja siempre disponible el frame más reciente."""
    cap = None
    while estado.running:
        if cap is None or not cap.isOpened():
            cap = cv2.VideoCapture(0)
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, config.ANCHO_IMAGEN)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, config.ALTO_IMAGEN)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            if not cap.isOpened():
                estado.alerta_camara_mostrada = True
                time.sleep(1.0)
                continue
            estado.alerta_camara_mostrada = False

        ret, frame = cap.read()
        if not ret:
            estado.alerta_camara_mostrada = True
            time.sleep(0.2)
            continue
        estado.alerta_camara_mostrada = False
        with estado.frame_lock:
            estado.ultimo_frame = frame
            estado.t_ultimo_frame = time.time()

    if cap:
        cap.release()


def _procesar_detecciones(estado: EstadoRobot, detecciones, frame_envio, ancho_real: int, escala: float):
    centro_x_frame = ancho_real // 2

    # Buscar la detección del objetivo con mayor confianza
    objetivo = None
    mejor_conf = -1.0
    for d in detecciones:
        label = str(d.get('label', '')).lower()
        conf_d = float(d.get('confidence', 0.0))
        if any(c in label for c in config.CLASES_OBJETIVO) and conf_d > mejor_conf:
            objetivo = d
            mejor_conf = conf_d

    if objetivo is None:
        estado.frames_det_circuito = 0
        estado.reset_info_mochila()
        return

    estado.t_ultima_deteccion = time.time()
    center_x = int(float(objetivo.get('center_x', centro_x_frame * escala)) / escala)
    conf     = float(objetivo.get('confidence', 0.0))
    error_x  = center_x - centro_x_frame

    alto_envio, ancho_envio = frame_envio.shape[:2]
    altura_pct = float(objetivo.get('altura_pct', 0.0))
    area_pct   = float(objetivo.get('area_pct', 0.0))
    if altura_pct == 0.0 and 'height' in objetivo and alto_envio > 0:
        altura_pct = float(objetivo['height']) / alto_envio
    if area_pct == 0.0 and 'width' in objetivo and 'height' in objetivo and ancho_envio > 0 and alto_envio > 0:
        area_pct = (float(objetivo['width']) * float(objetivo['height'])) / (ancho_envio * alto_envio)

    estado.info_mochila = {
        'detectada': True,
        'center_x': center_x,
        'error_x': error_x,
        'conf': conf,
        'altura_pct': altura_pct,
        'area_pct': area_pct,
    }

    # En RECORRIDO_CIRCUITO: esperar a que el objetivo esté cerca del centro horizontal para detenerse y avisar
    if estado.estado == EstadoSistema.RECORRIDO_CIRCUITO and not estado.objetivo_encontrado_en_vuelta:
        if abs(error_x) <= config.MARGEN_CENTRO_CIRCUITO_PX:
            estado.frames_det_circuito += 1
            if estado.frames_det_circuito >= config.FRAMES_DETECCION_CIRCUITO:
                activar_aviso_en_circuito(estado)
        else:
            estado.frames_det_circuito = 0
            estado.log_evento(
                f"👀 Objetivo en C{estado.cuadrante_actual} "
                f"(err {error_x:+d}px, esperando centro ±{config.MARGEN_CENTRO_CIRCUITO_PX}px)"
            )


def bucle_vision_yolo(estado: EstadoRobot):
    """Bucle principal: envía frames recientes al servidor YOLO y evalúa las detecciones."""
    sesion_http = requests.Session()
    t_frame_procesado = 0.0
    fallos_seguidos = 0
    t_ultimo_reintento = 0.0

    while estado.running:
        with estado.frame_lock:
            frame = estado.ultimo_frame
            t_captura = estado.t_ultimo_frame

        if frame is None or t_captura <= t_frame_procesado:
            time.sleep(0.005)
            continue
        t_frame_procesado = t_captura

        # Si el servidor YOLO está caído, reintentar cada 3 s
        if not estado.hw_servidor_ok:
            if time.time() - t_ultimo_reintento < 3.0:
                time.sleep(0.05)
                continue
            t_ultimo_reintento = time.time()
            actualizar_estado_servidor(estado, *test_servidor_yolo(estado))
            if not estado.hw_servidor_ok:
                continue

        ancho_real = frame.shape[1]
        escala = config.ANCHO_ENVIO_YOLO / ancho_real
        if escala < 1.0:
            frame_envio = cv2.resize(
                frame,
                (config.ANCHO_ENVIO_YOLO, int(frame.shape[0] * escala)),
                interpolation=cv2.INTER_AREA,
            )
        else:
            frame_envio = frame
            escala = 1.0

        _, encoded = cv2.imencode('.jpg', frame_envio, [cv2.IMWRITE_JPEG_QUALITY, config.CALIDAD_JPEG_ENVIO])

        try:
            res = sesion_http.post(
                estado.server_url,
                files={'image': ('frame.jpg', encoded.tobytes(), 'image/jpeg')},
                timeout=1.5,
            )
            data = res.json()
            estado.alerta_servidor_mostrada = False
            fallos_seguidos = 0
            detecciones = data if isinstance(data, list) else data.get('detections', [])
            _procesar_detecciones(estado, detecciones, frame_envio, ancho_real, escala)
        except Exception as e:
            fallos_seguidos += 1
            if fallos_seguidos >= 3:
                actualizar_estado_servidor(estado, False, f"Perdido ({estado.server_url}): {type(e).__name__}")
                fallos_seguidos = 0
            estado.alerta_servidor_mostrada = True
            time.sleep(0.2)
