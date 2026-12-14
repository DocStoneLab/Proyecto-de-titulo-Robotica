"""
hardware.py - Autodiagnóstico, comunicación serial con Arduinos y control de motores/sensores.
"""

import contextlib
import ctypes
import glob
import os
import statistics
import subprocess
import sys
import threading
import time

import cv2
import requests
import serial
import speech_recognition as sr

import config
from alert_sound import MAC_PARLANTE, sonar_pitido_cuadrante
from estado import EstadoRobot, EstadoSistema

# Referencia global para evitar que el garbage collector libere el callback C de ALSA
_c_error_handler = None


# ==========================================
# SUPRESOR DE MENSAJES C (ALSA / JACK / PyAudio)
# ==========================================
@contextlib.contextmanager
def suprimir_salida_c():
    """Redirige temporalmente stderr (descriptor 2) a /dev/null para silenciar JACK y ALSA."""
    old_stderr = None
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        old_stderr = os.dup(2)
        sys.stderr.flush()
        os.dup2(devnull, 2)
        os.close(devnull)
        yield
    except Exception:
        yield
    finally:
        if old_stderr is not None:
            try:
                sys.stderr.flush()
                os.dup2(old_stderr, 2)
                os.close(old_stderr)
            except Exception:
                pass


def silenciar_alsa():
    """Silencia el handler de errores interno de libasound a nivel de C."""
    global _c_error_handler
    try:
        err_func = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p)
        def _py_handler(filename, line, function, err, fmt):
            pass
        _c_error_handler = err_func(_py_handler)
        asound = ctypes.cdll.LoadLibrary('libasound.so.2')
        asound.snd_lib_error_set_handler(_c_error_handler)
    except Exception:
        pass


# ==========================================
# AUTODIAGNÓSTICO DE HARDWARE
# ==========================================
def test_microfono():
    with suprimir_salida_c():
        try:
            mics = sr.Microphone.list_microphone_names()
            if mics:
                return True, f"Conectado ({len(mics)} disp.)"
            return False, "No detectado"
        except Exception as e:
            return False, f"Error: {e}"


def test_parlante():
    try:
        res = subprocess.run(["bluetoothctl", "info", MAC_PARLANTE], capture_output=True, text=True, timeout=2)
        if "Connected: yes" in res.stdout:
            return True, f"Conectado ({MAC_PARLANTE})"
        subprocess.run(["bluetoothctl", "connect", MAC_PARLANTE], capture_output=True, timeout=3)
        res2 = subprocess.run(["bluetoothctl", "info", MAC_PARLANTE], capture_output=True, text=True, timeout=2)
        if "Connected: yes" in res2.stdout:
            return True, f"Reconectado ({MAC_PARLANTE})"
        return False, f"Desconectado ({MAC_PARLANTE})"
    except Exception as e:
        return False, f"Error: {e}"


def test_camara():
    try:
        cap_test = cv2.VideoCapture(0)
        if cap_test.isOpened():
            ret, _ = cap_test.read()
            cap_test.release()
            if ret:
                return True, "Conectada (/dev/video0)"
            return False, "Detectada pero sin señal de video"
        return False, "No detectada (/dev/video0)"
    except Exception as e:
        return False, f"Error: {e}"


def detectar_arduinos(estado: EstadoRobot):
    puertos = sorted(list(set(glob.glob('/dev/ttyACM*') + glob.glob('/dev/ttyUSB*'))))
    if not puertos:
        return (False, "No hay puertos /dev/ttyACM* ni /dev/ttyUSB*"), \
               (False, "No hay puertos /dev/ttyACM* ni /dev/ttyUSB*")

    msg_sensores = "No detectado"
    msg_motores  = "No detectado"
    ok_sensores  = False
    ok_motores   = False
    puerto_sensores = None
    puerto_motores  = None

    # 1. Buscar Arduino Sensores (115200 baud, transmite "TLM:")
    for p in puertos:
        try:
            s = serial.Serial(p, config.BAUD_SENSORES, timeout=0.3)
            t_inicio = time.time()
            encontrado = False
            while time.time() - t_inicio < 2.3:
                linea = s.readline().decode('utf-8', errors='ignore').strip()
                if "TLM:" in linea or "Arduino Sensores" in linea:
                    encontrado = True
                    break
            if encontrado:
                estado.ser_sensores = s
                puerto_sensores = p
                estado.puerto_sensores_asignado = p
                ok_sensores = True
                msg_sensores = f"Detectado en {p} (115200 baud, TLM activo)"
                break
            s.close()
        except Exception:
            pass

    # 2. Buscar Arduino Motores en puertos restantes (9600 baud)
    for p in [p for p in puertos if p != puerto_sensores]:
        try:
            s = serial.Serial(p, config.BAUD_MOTORES, timeout=0.3)
            time.sleep(0.2)
            s.write(b"\nK\nQ\n")
            s.flush()
            t_inicio = time.time()
            encontrado = False
            while time.time() - t_inicio < 2.3:
                linea = s.readline().decode('utf-8', errors='ignore').strip()
                if any(tag in linea for tag in ["SWITCH:", "POS:", "Motores", "Homing", "Listo", "Switch", "STEP:"]):
                    encontrado = True
                    break
            if encontrado:
                estado.ser_motores = s
                puerto_motores = p
                estado.puerto_motores_asignado = p
                ok_motores = True
                msg_motores = f"Detectado en {p} (9600 baud, control motores activo)"
                break
            s.close()
        except Exception:
            pass

    # 3. Asignación por descarte si solo uno respondió activamente
    puertos_libres = [p for p in puertos if p != puerto_sensores and p != puerto_motores]
    if ok_sensores and not ok_motores and puertos_libres:
        p_cand = puertos_libres[0]
        try:
            estado.ser_motores = serial.Serial(p_cand, config.BAUD_MOTORES, timeout=0.1)
            ok_motores = True
            estado.puerto_motores_asignado = p_cand
            msg_motores = f"Asignado en {p_cand} (9600 baud, por descarte)"
        except Exception as e:
            msg_motores = f"Error al abrir {p_cand}: {e}"
    elif ok_motores and not ok_sensores and puertos_libres:
        p_cand = puertos_libres[0]
        try:
            estado.ser_sensores = serial.Serial(p_cand, config.BAUD_SENSORES, timeout=0.1)
            ok_sensores = True
            estado.puerto_sensores_asignado = p_cand
            msg_sensores = f"Asignado en {p_cand} (115200 baud, por descarte)"
        except Exception as e:
            msg_sensores = f"Error al abrir {p_cand}: {e}"

    return (ok_sensores, msg_sensores), (ok_motores, msg_motores)


def test_servidor_yolo(estado: EstadoRobot):
    errores = []
    for ip in config.CANDIDATOS_IP_YOLO:
        base_url = f"http://{ip}:5000"
        detect_url = f"{base_url}/detect"
        try:
            res = requests.get(f"{base_url}/", timeout=1.2)
            if res.status_code in (200, 404, 405):
                estado.server_url = detect_url
                return True, f"En línea ({base_url})"
        except Exception as e:
            errores.append(f"{ip}: {type(e).__name__}")
        try:
            requests.post(detect_url, timeout=1.2)
            estado.server_url = detect_url
            return True, f"En línea ({detect_url})"
        except Exception:
            pass
    return False, "Sin respuesta :5000 -> " + "; ".join(errores)


def actualizar_estado_servidor(estado: EstadoRobot, ok: bool, msg: str):
    if ok and not estado.hw_servidor_ok:
        estado.log_evento(f"🌐 Servidor YOLO conectado: {estado.server_url}")
    estado.hw_servidor_ok = ok
    estado.msg_servidor = msg


def autodiagnostico_hardware(estado: EstadoRobot):
    print("\n" + "=" * 62)
    print("         AUTODIAGNÓSTICO MODULAR DEL SISTEMA (NAVBOT)         ")
    print("=" * 62)

    estado.hw_mic_ok, estado.msg_mic           = test_microfono()
    estado.hw_parlante_ok, estado.msg_parlante = test_parlante()
    estado.hw_camara_ok, estado.msg_camara     = test_camara()
    (estado.hw_sensores_ok, estado.msg_sensores), (estado.hw_motores_ok, estado.msg_motores) = detectar_arduinos(estado)
    estado.hw_servidor_ok, estado.msg_servidor = test_servidor_yolo(estado)

    print(f" [{'✅' if estado.hw_mic_ok else '❌'}] MICRÓFONO USB       : {estado.msg_mic}")
    print(f" [{'✅' if estado.hw_parlante_ok else '❌'}] PARLANTE BLUETOOTH  : {estado.msg_parlante}")
    print(f" [{'✅' if estado.hw_camara_ok else '❌'}] CÁMARA USB          : {estado.msg_camara}")
    print(f" [{'✅' if estado.hw_sensores_ok else '❌'}] ARDUINO SENSORES    : {estado.msg_sensores}")
    print(f" [{'✅' if estado.hw_motores_ok else '❌'}] ARDUINO MOTORES     : {estado.msg_motores}")
    print(f" [{'✅' if estado.hw_servidor_ok else '⚠️'}] SERVIDOR YOLO       : {estado.msg_servidor}")
    print("=" * 62)

    if not estado.hw_mic_ok:
        print(">> [AVISO] Micrófono no disponible. Usa comandos por teclado.")
    if not estado.hw_camara_ok:
        print(">> [AVISO] Cámara no detectada. La detección visual esperará conexión.")
    if not estado.hw_sensores_ok or not estado.hw_motores_ok:
        print(">> [AVISO] Arduinos no conectados. Órdenes se ejecutarán en modo simulación.")
    print(">> Sistema listo. Presiona 'b' para iniciar circuito, 'n' para cuadrantes, 'q' para salir.\n")


# ==========================================
# CONTROL DE MOTORES (SERIAL DEDUPLICADO)
# ==========================================
def enviar_motor(estado: EstadoRobot, cmd: str, forzar: bool = False):
    """Envía comando de tracción ('w', 'a', 's', 'd', ' ') al Arduino Motores."""
    ahora = time.time()
    estado.ultimo_comando_chasis = cmd
    pct_deseado = estado.velocidad_pwm_pct

    if (not forzar
            and cmd == estado.ultimo_cmd_enviado_ser
            and (ahora - estado.t_ultimo_envio_motor < 0.4)
            and (cmd == ' ' or pct_deseado == estado.pwm_enviado_pct)):
        return

    with estado.lock_motores:
        if estado.ser_motores and estado.ser_motores.is_open:
            try:
                if cmd != ' ' and pct_deseado != estado.pwm_enviado_pct:
                    estado.ser_motores.write(f"V{int(round(pct_deseado * 255 / 100))}\n".encode())
                    estado.pwm_enviado_pct = pct_deseado
                cmd_hw = {'a': 'd', 'd': 'a'}.get(cmd, cmd) if config.INVERTIR_GIRO_CHASIS else cmd
                estado.ser_motores.write(cmd_hw.encode())
                estado.ser_motores.flush()
                estado.ultimo_cmd_enviado_ser = cmd
                estado.t_ultimo_envio_motor = ahora
                estado.alerta_motores_mostrada = False
            except Exception:
                estado.alerta_motores_mostrada = True


def enviar_comando_aux_motores(estado: EstadoRobot, cmd: str):
    """Envía comandos auxiliares (ej. 'V153') al Arduino Motores."""
    with estado.lock_motores:
        if estado.ser_motores and estado.ser_motores.is_open:
            try:
                estado.ser_motores.write(f"{cmd}\n".encode())
                estado.ser_motores.flush()
                estado.alerta_motores_mostrada = False
            except Exception:
                estado.alerta_motores_mostrada = True


def ajustar_velocidad_pwm(estado: EstadoRobot, nuevo_pct: int):
    """Ajusta la velocidad PWM en Arduino Motores (20% a 100%)."""
    estado.velocidad_pwm_pct = max(20, min(100, int(nuevo_pct)))
    val_255 = int(round(estado.velocidad_pwm_pct * 255 / 100))
    enviar_comando_aux_motores(estado, f"V{val_255}")
    estado.pwm_enviado_pct = estado.velocidad_pwm_pct
    estado.log_evento(f"⚡ Velocidad PWM: {estado.velocidad_pwm_pct}% (V{val_255})")


# ==========================================
# HILOS DE LECTURA SERIAL (SENSORES Y MOTORES)
# ==========================================
def _procesar_telemetria(estado: EstadoRobot, linea: str):
    idx = linea.find("TLM:")
    partes = linea[idx + 4:].split(',')
    if len(partes) < 4:
        return

    dist_raw = int(partes[0].strip())
    if len(partes) >= 6:
        # HW-871 (5 canales): TLM:<dist>,<s1>,<s2>,<s3>,<s4>,<s5>
        lecturas = [1 if int(partes[i].strip()) else 0 for i in range(1, 6)]
        if config.INVERTIR_LOGICA_LINEA:
            lecturas = [1 - v for v in lecturas]
    else:
        # Compatibilidad con 3 sensores: [0, izq, cen, der, 0]
        tres = [1 if int(partes[i].strip()) else 0 for i in range(1, 4)]
        if config.INVERTIR_LOGICA_LINEA:
            tres = [1 - v for v in tres]
        lecturas = [0, tres[0], tres[1], tres[2], 0]

    if config.INVERTIR_SENSORES_LINEA:
        lecturas.reverse()
    estado.sensores_linea = lecturas

    ahora_tlm = time.time()
    for i, val in enumerate(lecturas):
        if val:
            estado.t_ultimo_sensor_linea[i] = ahora_tlm

    # Error ponderado y última dirección lateral para recuperar curvas
    activos = sum(lecturas)
    if activos > 0:
        err = sum(v * w for v, w in zip(lecturas, config.PESOS_SENSORES_LINEA)) / activos
        estado.error_linea = err
        if activos < 4 and not (lecturas[0] and lecturas[4]):
            if err < 0:
                estado.ultima_dir_linea = 'a'
                estado.ultima_dir_lateral = 'a'
            elif err > 0:
                estado.ultima_dir_linea = 'd'
                estado.ultima_dir_lateral = 'd'
            elif lecturas[2]:
                estado.ultima_dir_linea = 'w'

    # Conteo robusto de cruces de cuadrante en RECORRIDO_CIRCUITO:
    # 1) Los 5 sensores activos simultáneamente (11111)
    # 2) Ambos extremos (S1 y S5) activos con al menos CRUCE_SENSORES_SIMULTANEOS (ej. 11011 por reflejo)
    # 3) Los 5 sensores activados dentro de VENTANA_CRUCE_S (180 ms) con >= 3 activos ahora (cruce en diagonal)
    if estado.estado == EstadoSistema.RECORRIDO_CIRCUITO:
        todos_en_ventana = all(
            (ahora_tlm - t_s) <= config.VENTANA_CRUCE_S
            for t_s in estado.t_ultimo_sensor_linea
        )
        extremos_con_cruce = (
            lecturas[0] == 1
            and lecturas[4] == 1
            and activos >= config.CRUCE_SENSORES_SIMULTANEOS
        )
        es_cruce = all(lecturas) or extremos_con_cruce or (todos_en_ventana and activos >= 3)

        if es_cruce:
            estado.lecturas_cruce_seguidas += 1
            if (not estado.en_cruce_cuadrante
                    and estado.lecturas_cruce_seguidas >= config.LECTURAS_CRUCE_MIN
                    and (ahora_tlm - estado.t_ultimo_cuadrante >= config.COOLDOWN_CUADRANTE_S)):
                estado.en_cruce_cuadrante = True
                estado.t_ultimo_cuadrante = ahora_tlm
                estado.t_ultimo_sensor_linea = [0.0, 0.0, 0.0, 0.0, 0.0]
                estado.cuadrante_actual += 1
                if config.PITIDO_CUADRANTE:
                    threading.Thread(target=sonar_pitido_cuadrante, daemon=True).start()
                if estado.cuadrante_actual > estado.total_cuadrantes:
                    estado.cuadrante_actual = estado.total_cuadrantes
                    enviar_motor(estado, ' ', forzar=True)
                    estado.estado = EstadoSistema.REPOSO
                    resumen = (f"Objetivo en C{estado.cuadrante_objetivo}"
                               if estado.cuadrante_objetivo is not None else "Sin objetivo")
                    estado.log_evento(
                        f"🏁 Circuito completado ({estado.total_cuadrantes}/{estado.total_cuadrantes}) - {resumen}"
                    )
                else:
                    estado.log_evento(f"📍 Entrando a Cuadrante {estado.cuadrante_actual}/{estado.total_cuadrantes}")
        else:
            estado.lecturas_cruce_seguidas = 0
            if estado.en_cruce_cuadrante and activos <= 2 and not (lecturas[0] and lecturas[4]):
                estado.en_cruce_cuadrante = False

    # Filtro de mediana para ultrasonido
    if 0 < dist_raw < 400:
        estado.historial_distancias.append(dist_raw)
        validas = [d for d in estado.historial_distancias if d < 400]
        if validas:
            estado.distancia_frente = int(statistics.median(validas))
    else:
        estado.historial_distancias.append(999)
        if estado.historial_distancias.count(999) >= 3:
            estado.distancia_frente = 999

    estado.paquetes_sensores += 1
    estado.t_ultimo_tlm = time.time()
    estado.alerta_sensores_mostrada = False


def hilo_lectura_sensores(estado: EstadoRobot):
    while estado.running:
        if estado.ser_sensores and estado.ser_sensores.is_open:
            try:
                linea = estado.ser_sensores.readline().decode('utf-8', errors='ignore').strip()
                if "TLM:" in linea:
                    try:
                        _procesar_telemetria(estado, linea)
                    except ValueError:
                        pass
                if estado.ser_sensores.in_waiting > 256:
                    estado.ser_sensores.reset_input_buffer()
            except Exception:
                estado.alerta_sensores_mostrada = True
        time.sleep(0.002)


def hilo_lectura_motores(estado: EstadoRobot):
    while estado.running:
        if estado.ser_motores and estado.ser_motores.is_open:
            try:
                linea = estado.ser_motores.readline().decode('utf-8', errors='ignore').strip()
                if linea and "VEL:" in linea:
                    estado.log_evento(f"⚡ Arduino {linea}")
                if estado.ser_motores.in_waiting > 120:
                    estado.ser_motores.reset_input_buffer()
            except Exception:
                pass
        time.sleep(0.01)


def cerrar_puertos(estado: EstadoRobot):
    if estado.ser_sensores:
        try:
            estado.ser_sensores.close()
        except Exception:
            pass
    if estado.ser_motores:
        try:
            estado.ser_motores.close()
        except Exception:
            pass
