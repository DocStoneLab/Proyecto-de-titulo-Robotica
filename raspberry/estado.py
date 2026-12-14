"""
estado.py - Estados del robot y contenedor centralizado de datos compartidos entre hilos.
"""

import collections
import threading
from dataclasses import dataclass, field
from typing import Any, Optional

import config


class EstadoSistema:
    REPOSO             = "REPOSO"
    RECORRIDO_CIRCUITO = "RECORRIDO_CIRCUITO"
    AVISO_EN_CIRCUITO  = "AVISO_EN_CIRCUITO"


def _info_mochila_vacia():
    return {
        'detectada': False,
        'center_x': 0,
        'error_x': 0,
        'conf': 0.0,
        'altura_pct': 0.0,
        'area_pct': 0.0,
    }


@dataclass
class EstadoRobot:
    # Estado principal
    estado: str = EstadoSistema.REPOSO
    running: bool = True
    control_manual_activo: bool = False

    # Telemetría de sensores (HW-871 5 canales + HC-SR04)
    distancia_frente: int = 999
    historial_distancias: collections.deque = field(default_factory=lambda: collections.deque(maxlen=5))
    sensores_linea: list = field(default_factory=lambda: [0, 0, 0, 0, 0])
    t_ultimo_sensor_linea: list = field(default_factory=lambda: [0.0, 0.0, 0.0, 0.0, 0.0])
    error_linea: float = 0.0
    t_sin_linea_desde: float = 0.0
    ultima_dir_linea: str = 'w'
    ultima_dir_lateral: str = 'd'
    paquetes_sensores: int = 0
    t_ultimo_tlm: float = 0.0

    # Circuito por cuadrantes
    total_cuadrantes: int = config.TOTAL_CUADRANTES
    editando_cuadrantes: bool = False
    buffer_cuadrantes: str = ""
    cuadrante_actual: int = 0
    en_cruce_cuadrante: bool = False
    lecturas_cruce_seguidas: int = 0
    t_ultimo_cuadrante: float = 0.0
    objetivo_encontrado_en_vuelta: bool = False
    cuadrante_objetivo: Optional[int] = None
    frames_det_circuito: int = 0

    # Motores chasis
    ultimo_comando_chasis: str = ' '
    ultimo_cmd_enviado_ser: Optional[str] = None
    t_ultimo_envio_motor: float = 0.0
    velocidad_pwm_pct: int = config.VELOCIDAD_PWM_INICIAL
    pwm_enviado_pct: Optional[int] = None

    # Visión YOLO y cámara
    server_url: str = config.SERVER_URL_DEFAULT
    info_mochila: dict = field(default_factory=_info_mochila_vacia)
    t_ultima_deteccion: float = 0.0
    ultimo_frame: Any = None
    t_ultimo_frame: float = 0.0
    frame_lock: threading.Lock = field(default_factory=threading.Lock)

    # Puertos seriales y sincronización
    ser_sensores: Any = None
    ser_motores: Any = None
    lock_motores: threading.Lock = field(default_factory=threading.Lock)
    puerto_sensores_asignado: str = "No detectado"
    puerto_motores_asignado: str = "No detectado"

    # Autodiagnóstico de hardware
    hw_mic_ok: bool = False
    hw_parlante_ok: bool = False
    hw_camara_ok: bool = False
    hw_sensores_ok: bool = False
    hw_motores_ok: bool = False
    hw_servidor_ok: bool = False

    msg_mic: str = "Comprobando..."
    msg_parlante: str = "Comprobando..."
    msg_camara: str = "Comprobando..."
    msg_sensores: str = "Comprobando..."
    msg_motores: str = "Comprobando..."
    msg_servidor: str = "Comprobando..."

    alerta_camara_mostrada: bool = False
    alerta_servidor_mostrada: bool = False
    alerta_motores_mostrada: bool = False
    alerta_sensores_mostrada: bool = False

    # Interfaz / eventos
    ultima_voz_escuchada: str = "(esperando comando...)"
    ultimo_evento_teclado: str = "Esperando tecla..."
    ultimo_evento_sistema: str = "Sistema iniciado en REPOSO"

    def log_evento(self, msg: str) -> None:
        self.ultimo_evento_sistema = msg

    def reset_info_mochila(self) -> None:
        self.info_mochila = _info_mochila_vacia()
