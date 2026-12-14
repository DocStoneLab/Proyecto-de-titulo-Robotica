"""
navegacion.py - Seguimiento de línea (5 canales) y máquina de estados del circuito por cuadrantes.
"""

import threading
import time

import config
from alert_sound import anunciar_cuadrante, sonar_alerta, sonar_conexion
from estado import EstadoRobot, EstadoSistema
from hardware import enviar_motor


def iniciar_circuito(estado: EstadoRobot):
    """Inicia una vuelta completa del circuito desde el Cuadrante 1."""
    estado.control_manual_activo         = False
    estado.cuadrante_actual              = 1
    estado.en_cruce_cuadrante            = all(estado.sensores_linea) or (
        estado.sensores_linea[0] == 1
        and estado.sensores_linea[4] == 1
        and sum(estado.sensores_linea) >= config.CRUCE_SENSORES_SIMULTANEOS
    )  # Evita contar la marca de partida al salir
    estado.lecturas_cruce_seguidas       = 0
    estado.t_ultimo_sensor_linea         = [0.0, 0.0, 0.0, 0.0, 0.0]
    estado.t_ultimo_cuadrante            = time.time()
    estado.t_sin_linea_desde             = 0.0
    estado.objetivo_encontrado_en_vuelta = False
    estado.cuadrante_objetivo            = None
    estado.frames_det_circuito           = 0

    estado.log_evento(f"🚀 Recorrido de circuito iniciado (Cuadrante 1/{estado.total_cuadrantes})")
    threading.Thread(target=sonar_conexion, daemon=True).start()
    estado.estado = EstadoSistema.RECORRIDO_CIRCUITO


def detener_robot(estado: EstadoRobot, motivo: str = "Freno general (REPOSO)"):
    """Frena el chasis inmediatamente y vuelve al estado REPOSO."""
    estado.control_manual_activo = False
    enviar_motor(estado, ' ', forzar=True)
    estado.estado = EstadoSistema.REPOSO
    estado.log_evento(motivo)


def activar_aviso_en_circuito(estado: EstadoRobot):
    """Detiene el robot, reproduce el sonido de alerta, anuncia el cuadrante y reanuda el circuito."""
    if estado.estado != EstadoSistema.RECORRIDO_CIRCUITO:
        return

    estado.objetivo_encontrado_en_vuelta = True
    estado.cuadrante_objetivo            = estado.cuadrante_actual
    estado.frames_det_circuito           = 0
    estado.estado                        = EstadoSistema.AVISO_EN_CIRCUITO
    enviar_motor(estado, ' ', forzar=True)
    estado.log_evento(
        f"🎯 Objetivo centrado en Cuadrante {estado.cuadrante_actual}/{estado.total_cuadrantes}! Reproduciendo audio..."
    )

    def _sonar_y_continuar():
        try:
            sonar_alerta()
            if config.ANUNCIAR_CUADRANTE_VOZ and estado.cuadrante_objetivo is not None:
                ok_voz = anunciar_cuadrante(estado.cuadrante_objetivo)
                if not ok_voz:
                    estado.log_evento("⚠️ Sin voz TTS (instala en la RPi: sudo apt install espeak-ng)")
            time.sleep(config.PAUSA_TRAS_AUDIO_S)
        finally:
            if estado.running and estado.estado == EstadoSistema.AVISO_EN_CIRCUITO:
                estado.t_sin_linea_desde = 0.0  # No contar el tiempo detenido durante el audio como pérdida de cinta
                estado.estado = EstadoSistema.RECORRIDO_CIRCUITO
                estado.log_evento(
                    f"▶️ Continuando circuito hacia el inicio (Cuadrante {estado.cuadrante_actual}/{estado.total_cuadrantes})"
                )

    threading.Thread(target=_sonar_y_continuar, daemon=True).start()


def ejecutar_seguimiento_linea(estado: EstadoRobot):
    """Seguimiento de pista a 100 Hz para barra HW-871 de 5 canales (S1..S5)."""
    s = estado.sensores_linea
    activos = sum(s)

    if activos > 0:
        estado.t_sin_linea_desde = 0.0
        # Al cruzar una intersección (4+ sensores o ambos extremos S1 y S5 activos),
        # seguir recto para no girar encima del cruce y permitir que los 5 sensores lo lean limpio.
        if activos >= 4 or (s[0] and s[4]):
            enviar_motor(estado, 'w')
            return

        err = sum(v * w for v, w in zip(s, config.PESOS_SENSORES_LINEA)) / activos
        if err < 0:
            enviar_motor(estado, 'a')
        elif err > 0:
            enviar_motor(estado, 'd')
        else:
            enviar_motor(estado, 'w')  # Centrado (00100 / 01110)
    else:
        ahora = time.time()
        if estado.t_sin_linea_desde == 0.0:
            estado.t_sin_linea_desde = ahora
        sin_linea_s = ahora - estado.t_sin_linea_desde
        if sin_linea_s > config.TIEMPO_MAX_SIN_LINEA_S:
            estado.t_sin_linea_desde = 0.0
            detener_robot(estado, f"⚠️ Cinta perdida por más de {config.TIEMPO_MAX_SIN_LINEA_S:.0f}s: REPOSO")
        elif sin_linea_s < config.TIEMPO_GRACIA_RECTO_SIN_LINEA_S and estado.ultima_dir_linea == 'w':
            enviar_motor(estado, 'w')
        else:
            # Buscar la línea girando hacia el último lado donde se vio cinta
            enviar_motor(estado, estado.ultima_dir_lateral)


def hilo_control_navegacion(estado: EstadoRobot):
    """Lazo de control a 100 Hz (cada 10 ms), sincronizado con la telemetría de sensores."""
    while estado.running:
        if estado.estado == EstadoSistema.REPOSO:
            if not estado.control_manual_activo:
                enviar_motor(estado, ' ')
        elif estado.estado == EstadoSistema.RECORRIDO_CIRCUITO:
            ejecutar_seguimiento_linea(estado)
        elif estado.estado == EstadoSistema.AVISO_EN_CIRCUITO:
            enviar_motor(estado, ' ')
        time.sleep(0.01)
