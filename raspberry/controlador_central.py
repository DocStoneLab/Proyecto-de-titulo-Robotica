"""
controlador_central.py - Punto de entrada del Cerebro Maestro en Raspberry Pi (NAVBOT).

Arquitectura modular:
  - config.py     : constantes y parámetros ajustables
  - estado.py     : estado compartido entre hilos (EstadoRobot)
  - hardware.py   : autodiagnóstico, lectura de sensores (5CH + US) y envío a motores
  - navegacion.py : seguidor de línea, circuito por cuadrantes y avisos con audio/espeak
  - vision.py     : captura de cámara USB y detección de objetivo con servidor YOLO
  - interfaz.py   : dashboard ANSI en SSH, teclado en vivo y reconocimiento de voz
"""

import atexit
import threading

import alert_sound
from estado import EstadoRobot
from hardware import (
    autodiagnostico_hardware,
    cerrar_puertos,
    enviar_motor,
    hilo_lectura_motores,
    hilo_lectura_sensores,
    silenciar_alsa,
)
from interfaz import (
    guardar_terminal,
    hilo_dashboard_terminal,
    hilo_reconocimiento_voz,
    hilo_teclado,
    restaurar_terminal,
)
from navegacion import hilo_control_navegacion
from vision import bucle_vision_yolo, hilo_captura_camara

# Evitar prints directos de alert_sound que desarmen el dashboard ANSI
alert_sound.MODO_DASHBOARD = True


def main():
    guardar_terminal()
    atexit.register(restaurar_terminal)
    silenciar_alsa()

    estado = EstadoRobot()
    autodiagnostico_hardware(estado)

    hilos = [
        hilo_captura_camara,
        hilo_lectura_sensores,
        hilo_lectura_motores,
        hilo_control_navegacion,
        hilo_reconocimiento_voz,
        hilo_teclado,
        hilo_dashboard_terminal,
    ]
    for objetivo in hilos:
        threading.Thread(target=objetivo, args=(estado,), daemon=True).start()

    try:
        bucle_vision_yolo(estado)
    except KeyboardInterrupt:
        print("\nCerrando sistema...")
    finally:
        estado.running = False
        enviar_motor(estado, ' ', forzar=True)
        restaurar_terminal()
        cerrar_puertos(estado)
        print("\n>> Sistema detenido correctamente.")


if __name__ == '__main__':
    main()
