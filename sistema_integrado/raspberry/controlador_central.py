"""
controlador_central.py - Cerebro Maestro en Raspberry Pi (Con Autodiagnóstico Modular)

Funcionalidad:
1. Autodiagnóstico modular de inicio: prueba individualmente micrófono, parlante, cámara,
   Arduinos y servidor YOLO. Muestra un dashboard claro en la terminal SSH.
2. Silencia 100% las advertencias internas de ALSA y JACK a nivel de C.
3. Alerta 1 sola vez si un componente no es detectado o se desconecta en caliente.
4. Modo tolerante a fallos: permite probar el sistema aunque no todos los periféricos estén conectados.
5. Arquitectura multihilo desacoplada:
   - Hilo de lectura de sensores (Arduino 1 a 115200 baud) con freno de emergencia inmediato.
   - Hilo de control y navegación a 50 Hz (seguimiento de línea, pulsos de giro y barrido stepper)
     totalmente independiente de la latencia de cámara o red Wi-Fi/HTTP.
   - Hilo/bucle de visión YOLO (captura cámara y consulta al servidor Flask remoto).
   - Hilo de reconocimiento de voz y teclado SSH en tiempo real.
"""

import cv2
import requests
import serial
import time
import threading
import subprocess
import os
import sys
import ctypes
import contextlib
import glob
import unicodedata
import select
import termios
import tty
import atexit
import collections
import statistics
import speech_recognition as sr
import alert_sound
from alert_sound import sonar_alerta, sonar_conexion, MAC_PARLANTE

# Activar modo silencioso en alert_sound para no desarmar el dashboard ANSI
alert_sound.MODO_DASHBOARD = True

# ==========================================
# GESTIÓN Y RESTAURACIÓN DE TERMINAL SSH
# ==========================================
old_term_settings = None
if sys.stdin.isatty():
    try:
        old_term_settings = termios.tcgetattr(sys.stdin.fileno())
    except Exception:
        old_term_settings = None

def restaurar_terminal():
    global old_term_settings
    if old_term_settings is not None:
        try:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, old_term_settings)
        except Exception:
            pass
        old_term_settings = None
    try:
        sys.stdout.write("\033[?25h\n")
        sys.stdout.flush()
    except Exception:
        pass

atexit.register(restaurar_terminal)

# ==========================================
# SUPRESOR DE MENSAJES C (ALSA / JACK / PyAudio)
# ==========================================
@contextlib.contextmanager
def suprimir_salida_c():
    """Redirige temporalmente stderr (descriptor 2) a /dev/null para silenciar JACK y ALSA."""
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
        try:
            sys.stderr.flush()
            os.dup2(old_stderr, 2)
            os.close(old_stderr)
        except Exception:
            pass

# Silenciador auxiliar de ALSA
try:
    ERROR_HANDLER_FUNC = ctypes.CFUNCTYPE(None, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p)
    def py_error_handler(filename, line, function, err, fmt): pass
    c_error_handler = ERROR_HANDLER_FUNC(py_error_handler)
    asound = ctypes.cdll.LoadLibrary('libasound.so.2')
    asound.snd_lib_error_set_handler(c_error_handler)
except Exception:
    pass

# ==========================================
# CONFIGURACIÓN GENERAL
# ==========================================
CANDIDATOS_IP_YOLO = ['192.168.100.13', '192.168.100.89', '100.64.158.87']
SERVER_URL = f'http://{CANDIDATOS_IP_YOLO[0]}:5000/detect'

PUERTO_SENSORES = '/dev/ttyACM0'  # Arduino Sensores (Línea + Ultrasonido)
BAUD_SENSORES   = 115200

PUERTO_MOTORES  = '/dev/ttyUSB0'  # Arduino Motores + Stepper Cámara
BAUD_MOTORES    = 9600

CLASE_OBJETIVO          = 'mochila'
ANCHO_IMAGEN            = 640
CENTRO_X_OBJETIVO       = 320
MARGEN_CENTRO_PX        = 35        # Tolerancia en px para considerar centrada la mochila en cámara
MARGEN_ALINEACION_PASOS = 25        # Tolerancia en pasos (~4.4°) para considerar alineado el chasis con la cámara
DISTANCIA_OBJETIVO_CM   = 15        # Distancia en cm para detenerse ante el objetivo
DURACION_PULSO_GIRO_S   = 0.09      # Duración de cada pulso de giro del chasis al alinear con YOLO
TIEMPO_PERDIDA_OBJETIVO = 4.5       # Segundos sin ver la mochila antes de retomar seguimiento de pista

TRIGGER_VOZ_BUSCAR = [
    "donde esta la mochila",
    "dónde está la mochila",
    "busca la mochila",
    "buscar mochila",
    "donde esta mi mochila",
    "dónde está mi mochila",
    "encuentra la mochila",
]

TRIGGER_VOZ_RETORNO = [
    "listo",
    "para",
    "detente",
    "volver",
    "regresa",
    "detener",
]

TRIGGER_VOZ_PARAR = [
    "stop",
    "alto",
    "frena",
    "cancela",
    "cancelar",
]

# ==========================================
# ESTADOS DEL SISTEMA
# ==========================================
class EstadoSistema:
    REPOSO               = "REPOSO"
    SEGUIR_PISTA         = "SEGUIR_PISTA"
    ALINEANDO_MOCHILA    = "ALINEANDO_MOCHILA"
    AVANZANDO_A_MOCHILA  = "AVANZANDO_A_MOCHILA"
    EN_OBJETIVO_SONIDO   = "EN_OBJETIVO_SONIDO"
    RETORNO_A_PISTA      = "RETORNO_A_PISTA"

estado_actual = EstadoSistema.REPOSO

# Telemetría de sensores
distancia_frente     = 999
historial_distancias = collections.deque(maxlen=5)
linea_izq            = 0
linea_cen            = 0
linea_der            = 0
ultima_dir_linea     = 'w'          # Memoria del último lado de línea visto ('a' o 'd') para curvas

# Variables para interfaz en vivo (Dashboard)
ultima_voz_escuchada    = "(esperando comando...)"
ultimo_comando_chasis   = ' '
ultimo_cmd_enviado_ser  = None
t_ultimo_envio_motor    = 0.0
control_manual_activo   = False     # Permite mover con W/A/S/D en REPOSO sin ser pisado por el lazo
velocidad_pwm_pct       = 60        # Velocidad PWM sincronizada con VELOCIDAD_NORMAL (60%) en Arduino Motores
t_fin_pulso_giro        = 0.0       # Timestamp en que debe terminar el pulso corto de giro en alineación
ultimo_comando_stepper  = "Centrado (0)"
pos_stepper_actual      = 0
LIMITE_PAN_PASOS        = 450
estado_switch_hardware  = "Desconocido"
dir_stepper_barrido     = 1
t_ultimo_barrido        = 0.0
PASO_BARRIDO            = 15        # Pasos por incremento durante el barrido en pista (~2.6°)
LIMITE_BARRIDO_PASOS    = 142       # ±25° de barrido suave (142 pasos del 28BYJ-48)
info_mochila            = {'detectada': False, 'center_x': 0, 'error_x': 0, 'conf': 0.0}
ultimo_evento_teclado   = "Esperando tecla..."
ultimo_evento_sistema   = "Sistema iniciado en REPOSO"
t_ultima_deteccion      = 0.0       # Timestamp del último fotograma donde se vio la mochila
t_ultimo_track          = 0.0       # Timestamp del último ajuste de seguimiento de cámara
signo_tracking          = 1         # Sentido de corrección visual (+1 normal, -1 invertido)

def log_evento(msg):
    global ultimo_evento_sistema
    ultimo_evento_sistema = msg

# Variables de maniobra y retorno
direccion_giro_inicial = ' '
giro_neto_segundos     = 0.0        # Acumula giro neto (+ derecha 'd', - izquierda 'a')
tiempo_giro_ms         = 450
tiempo_avance_inicio   = 0.0
tiempo_avance_total    = 0.0
retorno_en_curso       = False

# Puertos seriales y locks de sincronización
ser_sensores = None
ser_motores  = None
lock_motores = threading.Lock()
puerto_sensores_asignado = "No detectado"
puerto_motores_asignado  = "No detectado"
running = True

# Banderas de estado de hardware
hw_mic_ok       = False
hw_parlante_ok  = False
hw_camara_ok    = False
hw_sensores_ok  = False
hw_motores_ok   = False
hw_servidor_ok  = False

# Mensajes detallados de autodiagnóstico para el panel permanente
msg_mic          = "Comprobando..."
msg_parlante     = "Comprobando..."
msg_camara       = "Comprobando..."
msg_sensores     = "Comprobando..."
msg_motores      = "Comprobando..."
msg_servidor     = "Comprobando..."

# Métricas de flujo de datos de sensores
paquetes_sensores = 0
t_ultimo_tlm      = 0.0

# Banderas para avisar 1 sola vez en desconexión
alerta_camara_mostrada   = False
alerta_servidor_mostrada = False
alerta_motores_mostrada  = False
alerta_sensores_mostrada = False

# ==========================================
# DIAGNÓSTICO MODULAR DE HARDWARE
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

def detectar_arduinos():
    global ser_sensores, ser_motores, puerto_sensores_asignado, puerto_motores_asignado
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

    # 1. Probar puertos a 115200 buscando Arduino Sensores (transmite "TLM:" autónomamente)
    for p in puertos:
        try:
            s = serial.Serial(p, BAUD_SENSORES, timeout=0.3)
            t_inicio = time.time()
            encontrado = False
            while time.time() - t_inicio < 2.3:
                linea = s.readline().decode('utf-8', errors='ignore').strip()
                if "TLM:" in linea or "Arduino Sensores" in linea:
                    encontrado = True
                    break
            if encontrado:
                ser_sensores = s
                puerto_sensores = p
                puerto_sensores_asignado = p
                ok_sensores = True
                msg_sensores = f"Detectado en {p} (115200 baud, TLM activo)"
                break
            else:
                s.close()
        except Exception:
            pass

    # 2. Probar puertos restantes a 9600 buscando Arduino Motores
    puertos_restantes = [p for p in puertos if p != puerto_sensores]
    for p in puertos_restantes:
        try:
            s = serial.Serial(p, BAUD_MOTORES, timeout=0.3)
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
                ser_motores = s
                puerto_motores = p
                puerto_motores_asignado = p
                ok_motores = True
                msg_motores = f"Detectado en {p} (9600 baud, control motores activo)"
                break
            else:
                s.close()
        except Exception:
            pass

    # 3. Asignación por descarte si solo uno respondió activamente
    puertos_libres = [p for p in puertos if p != puerto_sensores and p != puerto_motores]

    if ok_sensores and not ok_motores and puertos_libres:
        p_cand = puertos_libres[0]
        try:
            ser_motores = serial.Serial(p_cand, BAUD_MOTORES, timeout=0.1)
            ok_motores = True
            puerto_motores_asignado = p_cand
            msg_motores = f"Asignado en {p_cand} (9600 baud, por descarte)"
        except Exception as e:
            msg_motores = f"Error al abrir {p_cand}: {e}"

    elif ok_motores and not ok_sensores and puertos_libres:
        p_cand = puertos_libres[0]
        try:
            ser_sensores = serial.Serial(p_cand, BAUD_SENSORES, timeout=0.1)
            ok_sensores = True
            puerto_sensores_asignado = p_cand
            msg_sensores = f"Asignado en {p_cand} (115200 baud, por descarte)"
        except Exception as e:
            msg_sensores = f"Error al abrir {p_cand}: {e}"

    return (ok_sensores, msg_sensores), (ok_motores, msg_motores)

def test_servidor_yolo():
    global SERVER_URL
    for ip in CANDIDATOS_IP_YOLO:
        base_url = f"http://{ip}:5000"
        detect_url = f"{base_url}/detect"
        try:
            res = requests.get(f"{base_url}/", timeout=1.2)
            if res.status_code in [200, 404, 405]:
                SERVER_URL = detect_url
                return True, f"En línea ({base_url})"
        except Exception:
            pass
        try:
            res = requests.post(detect_url, timeout=1.2)
            SERVER_URL = detect_url
            return True, f"En línea ({detect_url})"
        except Exception:
            pass
    return False, f"Sin respuesta (probado: {', '.join(CANDIDATOS_IP_YOLO)}:5000)"

def autodiagnostico_hardware():
    global hw_mic_ok, hw_parlante_ok, hw_camara_ok, hw_sensores_ok, hw_motores_ok, hw_servidor_ok
    global msg_mic, msg_parlante, msg_camara, msg_sensores, msg_motores, msg_servidor

    print("\n" + "="*62)
    print("         AUTODIAGNÓSTICO MODULAR DEL SISTEMA (NAVBOT)         ")
    print("="*62)

    hw_mic_ok, msg_mic           = test_microfono()
    hw_parlante_ok, msg_parlante = test_parlante()
    hw_camara_ok, msg_camara     = test_camara()
    (hw_sensores_ok, msg_sensores), (hw_motores_ok, msg_motores) = detectar_arduinos()
    hw_servidor_ok, msg_servidor = test_servidor_yolo()

    print(f" [{'✅' if hw_mic_ok else '❌'}] MICRÓFONO USB       : {msg_mic}")
    print(f" [{'✅' if hw_parlante_ok else '❌'}] PARLANTE BLUETOOTH  : {msg_parlante}")
    print(f" [{'✅' if hw_camara_ok else '❌'}] CÁMARA USB          : {msg_camara}")
    print(f" [{'✅' if hw_sensores_ok else '❌'}] ARDUINO SENSORES    : {msg_sensores}")
    print(f" [{'✅' if hw_motores_ok else '❌'}] ARDUINO MOTORES     : {msg_motores}")
    print(f" [{'✅' if hw_servidor_ok else '⚠️'}] SERVIDOR YOLO       : {msg_servidor}")
    print("="*62)

    if not hw_mic_ok:
        print(">> [AVISO] Micrófono no disponible. Usa comandos por teclado.")
    if not hw_camara_ok:
        print(">> [AVISO] Cámara no detectada. La detección visual esperará conexión.")
    if not hw_sensores_ok or not hw_motores_ok:
        print(">> [AVISO] Arduinos no conectados. Órdenes se ejecutarán en modo simulación.")
    print(">> Sistema listo. Presiona 'b' para buscar, 'r' para retornar, 'q' para salir.\n")

# ==========================================
# ENVÍO SEGURO Y DEDUPLICADO A MOTORES
# ==========================================
def enviar_motor(cmd, forzar=False):
    """
    Envía un comando de tracción ('w', 'a', 's', 'd', ' ') al Arduino Motores.
    Evita saturar el puerto serial a 9600 baudios si el comando no ha cambiado.
    """
    global ultimo_comando_chasis, ultimo_cmd_enviado_ser, t_ultimo_envio_motor, alerta_motores_mostrada
    ahora = time.time()
    ultimo_comando_chasis = cmd

    # Solo transmitir por UART si cambió el comando, si se fuerza, o como keepalive cada 0.4s
    if not forzar and cmd == ultimo_cmd_enviado_ser and (ahora - t_ultimo_envio_motor < 0.4):
        return

    with lock_motores:
        if ser_motores and ser_motores.is_open:
            try:
                ser_motores.write(cmd.encode())
                ser_motores.flush()
                ultimo_cmd_enviado_ser = cmd
                t_ultimo_envio_motor = ahora
                alerta_motores_mostrada = False
            except Exception:
                if not alerta_motores_mostrada:
                    alerta_motores_mostrada = True

def enviar_comando_aux_motores(cmd):
    """Envía comandos de diagnóstico/configuración ('K', 'Z', 'I', 'H', 'Q', 'V...') sin alterar el estado del chasis."""
    global alerta_motores_mostrada
    with lock_motores:
        if ser_motores and ser_motores.is_open:
            try:
                ser_motores.write(f"{cmd}\n".encode())
                ser_motores.flush()
                alerta_motores_mostrada = False
            except Exception:
                if not alerta_motores_mostrada:
                    alerta_motores_mostrada = True

def ajustar_velocidad_pwm(nuevo_pct):
    """Ajusta la velocidad PWM en Arduino Motores (20% a 100%) enviando V<0..255>."""
    global velocidad_pwm_pct
    velocidad_pwm_pct = max(20, min(100, int(nuevo_pct)))
    val_255 = int(round(velocidad_pwm_pct * 255 / 100))
    enviar_comando_aux_motores(f"V{val_255}")
    log_evento(f"⚡ Velocidad PWM: {velocidad_pwm_pct}% (V{val_255})")

def girar_chasis_pulso(direccion, duracion_s=DURACION_PULSO_GIRO_S):
    """
    Activa un giro corto del chasis ('a' o 'd') durante `duracion_s` segundos.
    El hilo de control a 50 Hz frenará automáticamente el chasis al cumplirse `t_fin_pulso_giro`.
    Además registra el giro neto para el contragiro de retorno.
    """
    global t_fin_pulso_giro, direccion_giro_inicial, giro_neto_segundos
    ahora = time.time()
    # Si ya está ejecutando un pulso de giro, no acumular otro encima
    if ahora < t_fin_pulso_giro:
        return

    if direccion_giro_inicial == ' ':
        direccion_giro_inicial = direccion

    if direccion == 'd':
        giro_neto_segundos += duracion_s
    elif direccion == 'a':
        giro_neto_segundos -= duracion_s

    t_fin_pulso_giro = ahora + duracion_s
    enviar_motor(direccion, forzar=True)

def mover_stepper(steps):
    global ultimo_comando_stepper, pos_stepper_actual
    if steps == 0:
        return

    target_pos = max(-LIMITE_PAN_PASOS, min(LIMITE_PAN_PASOS, pos_stepper_actual + steps))
    effective_steps = target_pos - pos_stepper_actual
    if effective_steps == 0:
        return

    with lock_motores:
        if ser_motores and ser_motores.is_open:
            try:
                if effective_steps == -30:
                    ser_motores.write(b"<\n")
                elif effective_steps == 30:
                    ser_motores.write(b">\n")
                else:
                    ser_motores.write(f"T{effective_steps}\n".encode())
                ser_motores.flush()
                pos_stepper_actual = target_pos
                ultimo_comando_stepper = f"T{effective_steps:+d} pasos (enviado a {puerto_motores_asignado})"
            except Exception as e:
                ultimo_comando_stepper = f"Error stepper: {e}"
        else:
            pos_stepper_actual = target_pos
            ultimo_comando_stepper = "FALLO: Motores NO conectado"

def centrar_camara():
    global pos_stepper_actual, ultimo_comando_stepper
    with lock_motores:
        if ser_motores and ser_motores.is_open:
            try:
                ser_motores.write(b"C\n")
                ser_motores.flush()
            except Exception:
                pass
    pos_stepper_actual = 0
    ultimo_comando_stepper = f"Centrado (0) (enviado a {puerto_motores_asignado})"

# ==========================================
# HILO 1: LECTURA DE ARDUINO SENSORES (25 Hz)
# ==========================================
def hilo_lectura_sensores():
    global distancia_frente, linea_izq, linea_cen, linea_der, ultima_dir_linea
    global running, alerta_sensores_mostrada, paquetes_sensores, t_ultimo_tlm
    while running:
        if ser_sensores and ser_sensores.is_open:
            try:
                linea = ser_sensores.readline().decode('utf-8', errors='ignore').strip()
                if "TLM:" in linea:
                    idx = linea.find("TLM:")
                    partes = linea[idx+4:].split(',')
                    if len(partes) >= 4:
                        try:
                            dist_raw  = int(partes[0].strip())
                            linea_izq = int(partes[1].strip())
                            linea_cen = int(partes[2].strip())
                            linea_der = int(partes[3].strip())

                            # Recordar última desviación lateral para recuperar curvas si sale a (0,0,0)
                            if linea_izq and not linea_der:
                                ultima_dir_linea = 'a'
                            elif linea_der and not linea_izq:
                                ultima_dir_linea = 'd'
                            elif linea_cen and not linea_izq and not linea_der:
                                ultima_dir_linea = 'w'

                            # Filtro estabilizador de mediana contra rebotes y ruido acústico
                            if 0 < dist_raw < 400:
                                historial_distancias.append(dist_raw)
                                lecturas_validas = [d for d in historial_distancias if d < 400]
                                if lecturas_validas:
                                    distancia_frente = int(statistics.median(lecturas_validas))
                            else:
                                historial_distancias.append(999)
                                if historial_distancias.count(999) >= 3:
                                    distancia_frente = 999

                            paquetes_sensores += 1
                            t_ultimo_tlm = time.time()
                            alerta_sensores_mostrada = False

                            # Freno inmediato por ultrasonido sin esperar al hilo de cámara/YOLO
                            if estado_actual == EstadoSistema.AVANZANDO_A_MOCHILA:
                                if 0 < distancia_frente <= DISTANCIA_OBJETIVO_CM:
                                    notificar_llegada_mochila()

                        except ValueError:
                            pass
                elif "EVT:OBJETIVO_10CM" in linea and estado_actual != EstadoSistema.EN_OBJETIVO_SONIDO:
                    notificar_llegada_mochila()

                if ser_sensores.in_waiting > 120:
                    ser_sensores.reset_input_buffer()
            except Exception:
                if not alerta_sensores_mostrada:
                    alerta_sensores_mostrada = True
        time.sleep(0.005)

# ==========================================
# HILO 1B: LECTURA DE ARDUINO MOTORES Y STEPPER
# ==========================================
def hilo_lectura_motores():
    global running, pos_stepper_actual, estado_switch_hardware
    while running:
        if ser_motores and ser_motores.is_open:
            try:
                linea = ser_motores.readline().decode('utf-8', errors='ignore').strip()
                if linea:
                    if "POS:" in linea:
                        val = linea.split("POS:")[1].strip().split()[0]
                        try:
                            pos_stepper_actual = int(val)
                        except ValueError:
                            pass
                    elif "SWITCH:" in linea:
                        raw = linea.split("SWITCH:")[1].strip()
                        if "PRESIONADO" in raw:
                            estado_switch_hardware = "PRESIONADO (Centro 90°)"
                        else:
                            estado_switch_hardware = "LIBRE"
                    elif "INVERT:" in linea:
                        log_evento(f"Stepper giro invertido: {linea}")
                    elif "VEL:" in linea:
                        log_evento(f"⚡ Arduino {linea}")
                    elif any(k in linea for k in ["Homing", "Switch", "calibrado", "reestablecida", "centro"]):
                        log_evento(f"Stepper: {linea[:35]}")

                if ser_motores.in_waiting > 120:
                    ser_motores.reset_input_buffer()
            except Exception:
                pass
        time.sleep(0.01)

# ==========================================
# HILO 1C: LAZO RÁPIDO DE CONTROL Y NAVEGACIÓN (50 Hz)
# ==========================================
def hilo_control_navegacion():
    """
    Ejecuta a 50 Hz (cada 20 ms) el seguimiento de línea, el control de pulsos de giro,
    el barrido de búsqueda de la cámara y el frenado por ultrasonido.
    Corre en su propio hilo para que las peticiones HTTP a YOLO o la cámara NUNCA
    bloqueen ni retrasen la reacción de las ruedas.
    """
    global estado_actual, t_ultimo_barrido, dir_stepper_barrido, t_fin_pulso_giro

    while running:
        ahora = time.time()

        # 1. Estado REPOSO
        if estado_actual == EstadoSistema.REPOSO:
            if not control_manual_activo:
                enviar_motor(' ')

        # 2. Estado SEGUIR_PISTA (Seguidor de línea + Barrido suave de cámara)
        elif estado_actual == EstadoSistema.SEGUIR_PISTA:
            # Si se vio la mochila hace menos de 1.2s, pausar avance en pista para confirmar y alinear
            if ahora - t_ultima_deteccion > 1.2:
                ejecutar_seguimiento_linea()
            else:
                enviar_motor(' ')

            # Barrido automático de cámara (±25°) si no se ha visto la mochila en los últimos 2.0s
            if (ahora - t_ultima_deteccion > 2.0) and (ahora - t_ultimo_barrido >= 0.16):
                t_ultimo_barrido = ahora
                paso = PASO_BARRIDO * dir_stepper_barrido
                if pos_stepper_actual + paso >= LIMITE_BARRIDO_PASOS:
                    paso = LIMITE_BARRIDO_PASOS - pos_stepper_actual
                    dir_stepper_barrido = -1
                elif pos_stepper_actual + paso <= -LIMITE_BARRIDO_PASOS:
                    paso = -LIMITE_BARRIDO_PASOS - pos_stepper_actual
                    dir_stepper_barrido = 1
                if paso != 0:
                    mover_stepper(paso)

        # 3. Estado ALINEANDO_MOCHILA (Corte de pulsos de giro y recuperación si se pierde)
        elif estado_actual == EstadoSistema.ALINEANDO_MOCHILA:
            # Si terminó el pulso corto de giro, frenar el chasis mientras espera el siguiente frame YOLO
            if t_fin_pulso_giro > 0 and ahora >= t_fin_pulso_giro:
                t_fin_pulso_giro = 0.0
                enviar_motor(' ', forzar=True)

            # Si se perdió de vista la mochila por completo durante más de TIEMPO_PERDIDA_OBJETIVO
            if ahora - t_ultima_deteccion > TIEMPO_PERDIDA_OBJETIVO:
                enviar_motor(' ', forzar=True)
                centrar_camara()
                estado_actual = EstadoSistema.SEGUIR_PISTA
                log_evento("🔍 Mochila perdida de vista: retomando búsqueda en pista")

        # 4. Estado AVANZANDO_A_MOCHILA (Verificación continua de ultrasonido y pérdida de objetivo)
        elif estado_actual == EstadoSistema.AVANZANDO_A_MOCHILA:
            if 0 < distancia_frente <= DISTANCIA_OBJETIVO_CM:
                notificar_llegada_mochila()
            elif ahora - t_ultima_deteccion > 1.2:
                enviar_motor(' ')
                if ahora - t_ultima_deteccion > TIEMPO_PERDIDA_OBJETIVO:
                    centrar_camara()
                    estado_actual = EstadoSistema.SEGUIR_PISTA
                    log_evento("🔍 Objetivo perdido al avanzar: retomando búsqueda")
                else:
                    log_evento("⚠️ Objetivo fuera de visión, chasis en pausa")

        time.sleep(0.02)

# ==========================================
# HILO 2: RECONOCIMIENTO DE VOZ
# ==========================================
def iniciar_busqueda():
    global estado_actual, control_manual_activo, direccion_giro_inicial, giro_neto_segundos
    global tiempo_avance_inicio, tiempo_avance_total
    control_manual_activo  = False
    direccion_giro_inicial = ' '
    giro_neto_segundos     = 0.0
    tiempo_avance_inicio   = 0.0
    tiempo_avance_total    = 0.0
    log_evento("🚀 Búsqueda de mochila iniciada")
    threading.Thread(target=sonar_conexion, daemon=True).start()
    estado_actual = EstadoSistema.SEGUIR_PISTA

def hilo_reconocimiento_voz():
    global estado_actual, running, ultima_voz_escuchada, control_manual_activo
    if not hw_mic_ok:
        return

    with suprimir_salida_c():
        recognizer = sr.Recognizer()
        recognizer.dynamic_energy_threshold = True
        try:
            mic = sr.Microphone()
            with mic as source:
                recognizer.adjust_for_ambient_noise(source, duration=0.8)
        except Exception:
            return

    while running:
        if estado_actual == EstadoSistema.RETORNO_A_PISTA:
            time.sleep(0.3)
            continue

        try:
            with suprimir_salida_c():
                with mic as source:
                    audio = recognizer.listen(source, timeout=2.5, phrase_time_limit=3.5)
                texto = recognizer.recognize_google(audio, language="es-CL").lower()

            ultima_voz_escuchada = f"\"{texto}\""
            log_evento(f"Voz: \"{texto}\"")
            renderizar_dashboard()

            # 1. En reposo: escuchar orden para iniciar la búsqueda
            if estado_actual == EstadoSistema.REPOSO:
                if any(frase in texto for frase in TRIGGER_VOZ_BUSCAR):
                    iniciar_busqueda()

            # 2. En cualquier momento de la búsqueda o en el objetivo: escuchar 'listo', 'para', 'stop'
            elif estado_actual in [
                EstadoSistema.SEGUIR_PISTA,
                EstadoSistema.ALINEANDO_MOCHILA,
                EstadoSistema.AVANZANDO_A_MOCHILA,
                EstadoSistema.EN_OBJETIVO_SONIDO
            ]:
                if any(frase in texto for frase in TRIGGER_VOZ_PARAR):
                    control_manual_activo = False
                    enviar_motor(' ', forzar=True)
                    estado_actual = EstadoSistema.REPOSO
                    log_evento("🛑 Parada por voz (stop/alto)")
                    renderizar_dashboard()
                elif any(frase in texto for frase in TRIGGER_VOZ_RETORNO):
                    iniciar_retorno_a_pista()

        except sr.WaitTimeoutError:
            pass
        except sr.UnknownValueError:
            pass
        except Exception:
            pass

# ==========================================
# HILO 3: ENTRADA POR TECLADO EN VIVO (SSH DIRECTO)
# ==========================================
def leer_tecla_no_bloqueante(timeout=0.1):
    if not sys.stdin.isatty():
        time.sleep(timeout)
        return None
    try:
        rlist, _, _ = select.select([sys.stdin], [], [], timeout)
        if not rlist:
            return None
        ch = sys.stdin.read(1)
        if ch == '\x1b':
            rlist2, _, _ = select.select([sys.stdin], [], [], 0.04)
            if rlist2:
                ch2 = sys.stdin.read(1)
                if ch2 == '[':
                    rlist3, _, _ = select.select([sys.stdin], [], [], 0.04)
                    if rlist3:
                        ch3 = sys.stdin.read(1)
                        if ch3 == 'D': return 'left'
                        if ch3 == 'C': return 'right'
                        if ch3 == 'A': return 'up'
                        if ch3 == 'B': return 'down'
            return 'esc'
        return ch
    except Exception:
        return None

def hilo_teclado():
    global estado_actual, running, ultimo_evento_teclado, control_manual_activo

    if sys.stdin.isatty():
        try:
            tty.setcbreak(sys.stdin.fileno())
            attrs = termios.tcgetattr(sys.stdin.fileno())
            attrs[3] &= ~termios.ECHO
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, attrs)
        except Exception:
            pass

    while running:
        try:
            if sys.stdin.isatty():
                tecla = leer_tecla_no_bloqueante(timeout=0.1)
                if not tecla:
                    continue
                cmd = tecla.lower()
            else:
                line = sys.stdin.readline()
                if not line:
                    time.sleep(0.2)
                    continue
                cmd = line.strip().lower()

            if cmd in ['j', 'left']:
                mover_stepper(-30)
                ultimo_evento_teclado = "Cámara Izquierda (-30 pasos)"
                renderizar_dashboard()
            elif cmd in ['l', 'right']:
                mover_stepper(30)
                ultimo_evento_teclado = "Cámara Derecha (+30 pasos)"
                renderizar_dashboard()
            elif cmd in ['h', 'c']:
                centrar_camara()
                ultimo_evento_teclado = "Cámara Centrada al frente (0)"
                renderizar_dashboard()
            elif cmd == 'b':
                ultimo_evento_teclado = "Búsqueda Iniciada ('b')"
                iniciar_busqueda()
                renderizar_dashboard()
            elif cmd == 'r':
                ultimo_evento_teclado = "Retorno a pista Iniciado ('r')"
                iniciar_retorno_a_pista()
                renderizar_dashboard()
            elif cmd in [' ', 'stop']:
                control_manual_activo = False
                enviar_motor(' ', forzar=True)
                estado_actual = EstadoSistema.REPOSO
                ultimo_evento_teclado = "Freno general (REPOSO)"
                renderizar_dashboard()
            elif cmd in ['w', 'up']:
                estado_actual = EstadoSistema.REPOSO
                control_manual_activo = True
                enviar_motor('w', forzar=True)
                ultimo_evento_teclado = f"Avanzar chasis manual (w, {velocidad_pwm_pct}%)"
                renderizar_dashboard()
            elif cmd in ['s', 'down']:
                estado_actual = EstadoSistema.REPOSO
                control_manual_activo = True
                enviar_motor('s', forzar=True)
                ultimo_evento_teclado = f"Retroceder chasis manual (s, {velocidad_pwm_pct}%)"
                renderizar_dashboard()
            elif cmd == 'a':
                estado_actual = EstadoSistema.REPOSO
                control_manual_activo = True
                enviar_motor('a', forzar=True)
                ultimo_evento_teclado = f"Giro izquierda chasis manual (a, {velocidad_pwm_pct}%)"
                renderizar_dashboard()
            elif cmd == 'd':
                estado_actual = EstadoSistema.REPOSO
                control_manual_activo = True
                enviar_motor('d', forzar=True)
                ultimo_evento_teclado = f"Giro derecha chasis manual (d, {velocidad_pwm_pct}%)"
                renderizar_dashboard()
            elif cmd in ['+', '=']:
                ajustar_velocidad_pwm(velocidad_pwm_pct + 10)
                ultimo_evento_teclado = f"Subir velocidad PWM ({velocidad_pwm_pct}%)"
                renderizar_dashboard()
            elif cmd == '-':
                ajustar_velocidad_pwm(velocidad_pwm_pct - 10)
                ultimo_evento_teclado = f"Bajar velocidad PWM ({velocidad_pwm_pct}%)"
                renderizar_dashboard()
            elif cmd == 'k':
                enviar_comando_aux_motores('K')
                ultimo_evento_teclado = "Diagnóstico switch (K)"
                renderizar_dashboard()
            elif cmd == 'z':
                enviar_comando_aux_motores('Z')
                ultimo_evento_teclado = "Test LEDs ULN2003 (Z: A->B->C->D)"
                renderizar_dashboard()
            elif cmd == 'i':
                enviar_comando_aux_motores('I')
                ultimo_evento_teclado = "Invertir sentido giro cámara (I)"
                renderizar_dashboard()
            elif cmd == 'q':
                ultimo_evento_teclado = "Saliendo..."
                running = False
                break
        except Exception:
            break

# ==========================================
# LÓGICA DE NAVEGACIÓN Y SONIDO
# ==========================================
def notificar_llegada_mochila():
    global estado_actual, tiempo_avance_total
    if estado_actual == EstadoSistema.EN_OBJETIVO_SONIDO:
        return
    estado_actual = EstadoSistema.EN_OBJETIVO_SONIDO
    enviar_motor(' ', forzar=True)
    if tiempo_avance_inicio > 0:
        tiempo_avance_total = time.time() - tiempo_avance_inicio
    log_evento("🎯 Objetivo mochila alcanzado (<=15 cm)")
    centrar_camara()
    threading.Thread(target=sonar_alerta, daemon=True).start()

def iniciar_retorno_a_pista():
    global estado_actual, retorno_en_curso, tiempo_avance_total
    if retorno_en_curso or estado_actual == EstadoSistema.RETORNO_A_PISTA:
        return
    if estado_actual == EstadoSistema.AVANZANDO_A_MOCHILA and tiempo_avance_inicio > 0 and tiempo_avance_total == 0:
        tiempo_avance_total = time.time() - tiempo_avance_inicio
    retorno_en_curso = True
    estado_actual = EstadoSistema.RETORNO_A_PISTA
    log_evento("🔄 Retorno a pista iniciado")
    centrar_camara()
    threading.Thread(target=ejecutar_maniobra_retorno, daemon=True).start()

def ejecutar_maniobra_retorno():
    global estado_actual, retorno_en_curso, direccion_giro_inicial, giro_neto_segundos
    global tiempo_avance_inicio, tiempo_avance_total
    try:
        log_evento(">> [RETORNO] Retrocediendo hacia la cinta...")
        enviar_motor('s', forzar=True)

        t_inicio_rev = time.time()
        tiempo_max_rev = (tiempo_avance_total if tiempo_avance_total > 0 else 2.5) + 2.0

        while running and (time.time() - t_inicio_rev < tiempo_max_rev):
            if linea_izq or linea_cen or linea_der:
                log_evento(">> [RETORNO] ¡Cinta detectada! Frenando.")
                enviar_motor(' ', forzar=True)
                break
            time.sleep(0.02)

        enviar_motor(' ', forzar=True)
        time.sleep(0.25)

        # Determinar dirección y duración de contragiro según el giro neto acumulado
        duracion_contragiro = min(1.2, max(0.35, abs(giro_neto_segundos))) if abs(giro_neto_segundos) > 0.05 else (tiempo_giro_ms / 1000.0)
        dir_contragiro = ' '
        if giro_neto_segundos > 0.05:
            dir_contragiro = 'a'
        elif giro_neto_segundos < -0.05:
            dir_contragiro = 'd'
        elif direccion_giro_inicial == 'a':
            dir_contragiro = 'd'
        elif direccion_giro_inicial == 'd':
            dir_contragiro = 'a'

        if dir_contragiro in ['a', 'd']:
            lado_txt = "IZQUIERDA" if dir_contragiro == 'a' else "DERECHA"
            log_evento(f">> [RETORNO] Contragiro a la {lado_txt} ({duracion_contragiro:.2f}s)...")
            enviar_motor(dir_contragiro, forzar=True)
            t_giro_ini = time.time()
            while running and (time.time() - t_giro_ini < duracion_contragiro):
                # Si a mitad del contragiro el sensor central ya enganchó la cinta tras al menos 200ms, parar
                if (time.time() - t_giro_ini > 0.20) and linea_cen:
                    break
                time.sleep(0.02)

        enviar_motor(' ', forzar=True)
        direccion_giro_inicial = ' '
        giro_neto_segundos     = 0.0
        tiempo_avance_inicio   = 0.0
        tiempo_avance_total    = 0.0
        log_evento(">> [RETORNO] Reenganche completado. Reanudando pista.")
        if running:
            estado_actual = EstadoSistema.SEGUIR_PISTA
    finally:
        retorno_en_curso = False

def ejecutar_seguimiento_linea():
    """
    Lógica de seguimiento de pista a 50 Hz con memoria de última dirección lateral
    para recuperar la cinta en curvas cerradas cuando los 3 sensores leen (0, 0, 0).
    """
    if linea_cen and not linea_izq and not linea_der:
        enviar_motor('w')
    elif linea_izq and not linea_der:
        enviar_motor('a')
    elif linea_der and not linea_izq:
        enviar_motor('d')
    elif linea_izq and linea_cen and linea_der:
        enviar_motor('w')
    else:
        # Si ningún sensor ve la línea (0,0,0), recuperar hacia el último borde detectado
        enviar_motor(ultima_dir_linea)

# ==========================================
# INTERFAZ EN VIVO: DASHBOARD EN TERMINAL
# ==========================================
def display_width(s):
    w = 0
    for c in s:
        if unicodedata.category(c) == 'Mn' or c == '\ufe0f':
            continue
        eaw = unicodedata.east_asian_width(c)
        if eaw in ('W', 'F'):
            w += 2
        else:
            w += 1
    return w

def make_box_row(content, total_width=76):
    prefix = "║ "
    suffix = " ║"
    w_fixed = display_width(prefix) + display_width(suffix)
    avail = total_width - w_fixed
    t = ""
    w_t = 0
    for c in content:
        cw = 2 if unicodedata.east_asian_width(c) in ('W', 'F') else (0 if (unicodedata.category(c) == 'Mn' or c == '\ufe0f') else 1)
        if w_t + cw > avail:
            break
        t += c
        w_t += cw
    padding = " " * max(0, avail - w_t)
    return f"{prefix}{t}{padding}{suffix}"

def renderizar_dashboard():
    if not sys.stdin.isatty():
        return

    # 0. Símbolos de diagnóstico de hardware
    sim_mic = "✅" if hw_mic_ok else "❌"
    sim_par = "✅" if hw_parlante_ok else "❌"
    sim_cam = "✅" if hw_camara_ok else "❌"
    sim_sen = "✅" if hw_sensores_ok else "❌"
    sim_mot = "✅" if hw_motores_ok else "❌"
    sim_srv = "✅" if hw_servidor_ok else "⚠️"

    # 1. Sensores de línea (TCRT5000)
    izq_sym = "■" if linea_izq else "□"
    cen_sym = "■" if linea_cen else "□"
    der_sym = "■" if linea_der else "□"

    if paquetes_sensores > 0 and (time.time() - t_ultimo_tlm < 1.0):
        flujo_str = f"Activo ({paquetes_sensores} lecturas)"
    elif paquetes_sensores > 0:
        flujo_str = "⚠️ Pausado / Señal perdida"
    else:
        flujo_str = "❌ Sin datos (Verifica USB/puerto)"

    linea_str = f"[{izq_sym} IZQ] [{cen_sym} CEN] [{der_sym} DER]  ({linea_izq},{linea_cen},{linea_der}) | {flujo_str}"

    # 2. Sensor Ultrasonido
    if distancia_frente <= DISTANCIA_OBJETIVO_CM:
        dist_str = f"🛑 {distancia_frente} cm (¡MUY CERCA / OBJETIVO!)"
    elif distancia_frente < 100:
        dist_str = f"⚠️ {distancia_frente} cm (Cercano)"
    elif distancia_frente < 400:
        dist_str = f"{distancia_frente} cm"
    else:
        dist_str = "> 100 cm (Despejado)"

    # 3. Motores Chasis
    motor_desc = {
        'w': "AVANZAR (Adelante)",
        's': "RETROCEDER (Reversa)",
        'a': "GIRAR A LA IZQUIERDA",
        'd': "GIRAR A LA DERECHA",
        ' ': "DETENIDO / FRENO"
    }.get(ultimo_comando_chasis, f"Comando '{ultimo_comando_chasis}'")

    # 4. Stepper Cámara
    grados_aprox = int(pos_stepper_actual * 360 / 2048)
    stepper_str = f"{pos_stepper_actual:+d} pasos ({grados_aprox:+d}°) | {ultimo_comando_stepper}"
    if estado_switch_hardware != "Desconocido":
        stepper_str += f" | Sw: {estado_switch_hardware}"

    # 5. Visión YOLO
    if info_mochila['detectada']:
        dir_err = "IZQUIERDA" if info_mochila['error_x'] < 0 else "DERECHA" if info_mochila['error_x'] > 0 else "CENTRADA"
        vision_str = f"🎯 ENCONTRADA | X={info_mochila['center_x']}px | Error={info_mochila['error_x']:+d}px ({dir_err}) | Conf={info_mochila['conf']*100:.0f}%"
    else:
        if estado_actual == EstadoSistema.SEGUIR_PISTA:
            vision_str = "🔍 Buscando... (Barrido de cámara ±25°)"
        elif estado_actual == EstadoSistema.REPOSO:
            vision_str = "⏸️ Sistema en reposo (esperando orden)"
        else:
            vision_str = "❌ No visible en este fotograma"

    top = "╔" + "═"*74 + "╗"
    div = "╠" + "═"*74 + "╣"
    bot = "╚" + "═"*74 + "╝"

    rows = [
        top,
        make_box_row("NAVBOT - PANEL DE MONITOREO EN TIEMPO REAL".center(72)),
        make_box_row(f"ESTADO DEL ROBOT : [ {estado_actual.center(22)} ]"),
        div,
        make_box_row("🛠️ DIAGNÓSTICO DE HARDWARE:"),
        make_box_row(f"   [{sim_mic}] MICRÓFONO USB    : {msg_mic}"),
        make_box_row(f"   [{sim_par}] PARLANTE BT      : {msg_parlante}"),
        make_box_row(f"   [{sim_cam}] CÁMARA USB       : {msg_camara}"),
        make_box_row(f"   [{sim_sen}] ARDUINO SENSORES : {msg_sensores}"),
        make_box_row(f"   [{sim_mot}] ARDUINO MOTORES  : {msg_motores}"),
        make_box_row(f"   [{sim_srv}] SERVIDOR YOLO    : {msg_servidor}"),
        div,
        make_box_row(f"📡 SENSORES LÍNEA : {linea_str}"),
        make_box_row(f"📏 ULTRASONIDO    : {dist_str}"),
        make_box_row(f"⚙️ MOTORES CHASIS : {motor_desc} | Vel PWM: {velocidad_pwm_pct}%"),
        make_box_row(f"🎥 CÁMARA (PAN)   : {stepper_str}"),
        make_box_row(f"🎯 VISIÓN YOLO    : {vision_str}"),
        make_box_row(f"🎤 VOZ ESCUCHADA  : {ultima_voz_escuchada}"),
        div,
        make_box_row(f"⌨️ ÚLTIMA ACCIÓN  : {ultimo_evento_teclado}"),
        make_box_row(f"📢 ESTADO / EVENTO: {ultimo_evento_sistema}"),
        div,
        make_box_row("⌨️ TECLAS DIRECTAS (Sin presionar Enter):"),
        make_box_row("   [w/a/s/d] Mover Chasis | [+/-] Vel PWM | [ESPACIO] Frenar | [q] Salir"),
        make_box_row("   [j/◄] Cám Izq | [l/►] Cám Der | [h] Centrar | [b] Buscar | [r] Volver"),
        bot
    ]

    panel = "\033[H" + "\n".join(f"{r}\033[K" for r in rows) + "\n\033[K"
    sys.stdout.write(panel)
    sys.stdout.flush()

def hilo_dashboard_terminal():
    global running
    time.sleep(2.5)

    if running and sys.stdin.isatty():
        sys.stdout.write("\033[2J\033[H\033[?25l")
        sys.stdout.flush()

    while running:
        try:
            renderizar_dashboard()
            time.sleep(0.5)
        except Exception:
            pass

# ==========================================
# BUCLE PRINCIPAL (CÁMARA + VISIÓN YOLO)
# ==========================================
def main():
    global estado_actual, running, tiempo_avance_inicio
    global alerta_camara_mostrada, alerta_servidor_mostrada
    global info_mochila, t_ultima_deteccion, t_ultimo_track

    # 1. Autodiagnóstico modular de inicio
    autodiagnostico_hardware()

    # 2. Iniciar hilos independientes (Sensores, Motores, Control 50 Hz, Voz, Teclado, Dashboard)
    threading.Thread(target=hilo_lectura_sensores, daemon=True).start()
    threading.Thread(target=hilo_lectura_motores, daemon=True).start()
    threading.Thread(target=hilo_control_navegacion, daemon=True).start()
    threading.Thread(target=hilo_reconocimiento_voz, daemon=True).start()
    threading.Thread(target=hilo_teclado, daemon=True).start()
    threading.Thread(target=hilo_dashboard_terminal, daemon=True).start()

    cap = None
    frame_counter = 0

    try:
        while running:
            # Gestión de apertura de cámara (si no está conectada, el hilo de control 50 Hz sigue operando)
            if cap is None or not cap.isOpened():
                cap = cv2.VideoCapture(0)
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, ANCHO_IMAGEN)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
                if not cap.isOpened():
                    if not alerta_camara_mostrada:
                        alerta_camara_mostrada = True
                    time.sleep(1.0)
                    continue
                else:
                    alerta_camara_mostrada = False

            ret, frame = cap.read()
            if not ret:
                if not alerta_camara_mostrada:
                    alerta_camara_mostrada = True
                time.sleep(0.2)
                continue
            else:
                alerta_camara_mostrada = False

            frame_counter += 1

            # Transmisión y procesamiento continuo con YOLO (1 de cada 3 frames)
            if frame_counter % 3 == 0:
                for _ in range(4):
                    cap.grab()
                ret_fresh, frame_fresh = cap.retrieve()
                if ret_fresh and frame_fresh is not None:
                    frame = frame_fresh

                ancho_real = frame.shape[1] if frame is not None else ANCHO_IMAGEN
                centro_x_frame = ancho_real // 2

                _, encoded = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 50])

                try:
                    res = requests.post(
                        SERVER_URL,
                        files={'image': ('frame.jpg', encoded.tobytes(), 'image/jpeg')},
                        timeout=2.0
                    )
                    data = res.json()
                    alerta_servidor_mostrada = False

                    detecciones = data if isinstance(data, list) else data.get('detections', [])

                    # Buscar la detección de mochila con mayor confianza
                    mochila = None
                    mejor_conf = -1.0
                    for d in detecciones:
                        label = str(d.get('label', '')).lower()
                        conf_d = float(d.get('confidence', 0.0))
                        if ('mochila' in label or 'backpack' in label or label == '0') and conf_d > mejor_conf:
                            mochila = d
                            mejor_conf = conf_d

                    if mochila is not None:
                        t_ultima_deteccion = time.time()
                        center_x = int(mochila.get('center_x', centro_x_frame))
                        conf = float(mochila.get('confidence', 0.0))
                        error_x  = center_x - centro_x_frame

                        info_mochila = {
                            'detectada': True,
                            'center_x': center_x,
                            'error_x': error_x,
                            'conf': conf
                        }

                        # 1. En REPOSO: solo la cámara sigue la mochila (sin mover las ruedas)
                        if estado_actual == EstadoSistema.REPOSO:
                            if abs(error_x) > 28 and (time.time() - t_ultimo_track >= 0.18):
                                t_ultimo_track = time.time()
                                steps_stepper = int(error_x * 0.07 * signo_tracking)
                                if steps_stepper == 0:
                                    steps_stepper = 4 if (error_x * signo_tracking) > 0 else -4
                                steps_stepper = max(-25, min(25, steps_stepper))
                                mover_stepper(steps_stepper)

                        # 2. En BÚSQUEDA (SEGUIR_PISTA / ALINEANDO_MOCHILA / AVANZANDO_A_MOCHILA):
                        #    Coordinación simultánea Cámara + Giro del Chasis para salir de la línea y encarar la mochila
                        elif estado_actual in [
                            EstadoSistema.SEGUIR_PISTA,
                            EstadoSistema.ALINEANDO_MOCHILA,
                            EstadoSistema.AVANZANDO_A_MOCHILA
                        ]:
                            # Calcular cuántos pasos necesita la cámara para centrar la mochila en la imagen
                            steps_visual = 0
                            if abs(error_x) > 25:
                                steps_visual = int(error_x * 0.07 * signo_tracking)
                                if steps_visual == 0:
                                    steps_visual = 4 if (error_x * signo_tracking) > 0 else -4
                                steps_visual = max(-25, min(25, steps_visual))

                            # Caso A: La cámara está girada respecto al frente del chasis (|pos_stepper| > 25 pasos)
                            if abs(pos_stepper_actual) > MARGEN_ALINEACION_PASOS:
                                estado_actual = EstadoSistema.ALINEANDO_MOCHILA
                                dir_giro = 'd' if pos_stepper_actual > 0 else 'a'
                                girar_chasis_pulso(dir_giro)

                                # Mientras el chasis gira hacia la mochila, regresamos suavemente la cámara hacia 0°
                                # combinando la compensación del giro con el seguimiento visual en UN SOLO movimiento
                                if time.time() - t_ultimo_track >= 0.16:
                                    t_ultimo_track = time.time()
                                    compensacion_chasis = -15 if pos_stepper_actual > 0 else 15
                                    pasos_combinados = max(-25, min(25, steps_visual + compensacion_chasis))
                                    if abs(pasos_combinados) >= 3:
                                        mover_stepper(pasos_combinados)

                            # Caso B: La cámara ya apunta casi al frente (|pos_stepper| <= 25), pero la mochila
                            #         está descentrada en la imagen (|error_x| > 35 px)
                            elif abs(error_x) > MARGEN_CENTRO_PX:
                                estado_actual = EstadoSistema.ALINEANDO_MOCHILA
                                if time.time() - t_ultimo_track >= 0.16 and steps_visual != 0:
                                    t_ultimo_track = time.time()
                                    mover_stepper(steps_visual)
                                dir_giro = 'd' if (error_x * signo_tracking) > 0 else 'a'
                                girar_chasis_pulso(dir_giro)

                            # Caso C: Cámara al frente (|pos_stepper| <= 25) Y mochila centrada en imagen (|error_x| <= 35 px)
                            #         -> El robot ya está mirando de frente a la mochila: avanzar hacia ella
                            else:
                                if time.time() - t_ultimo_track >= 0.18 and abs(steps_visual) >= 4:
                                    t_ultimo_track = time.time()
                                    mover_stepper(steps_visual)

                                if estado_actual != EstadoSistema.AVANZANDO_A_MOCHILA:
                                    estado_actual = EstadoSistema.AVANZANDO_A_MOCHILA
                                    if tiempo_avance_inicio == 0.0:
                                        tiempo_avance_inicio = time.time()
                                    log_evento("🎯 Mochila encarada: avanzando al objetivo")

                                if 0 < distancia_frente <= DISTANCIA_OBJETIVO_CM:
                                    notificar_llegada_mochila()
                                else:
                                    enviar_motor('w')
                    else:
                        info_mochila = {'detectada': False, 'center_x': 0, 'error_x': 0, 'conf': 0.0}

                except Exception:
                    if not alerta_servidor_mostrada:
                        alerta_servidor_mostrada = True

            time.sleep(0.03)

    except KeyboardInterrupt:
        print("\nCerrando sistema...")
    finally:
        running = False
        enviar_motor(' ', forzar=True)
        restaurar_terminal()
        if cap: cap.release()
        if ser_sensores: ser_sensores.close()
        if ser_motores: ser_motores.close()
        print("\n>> Sistema detenido correctamente.")

if __name__ == '__main__':
    main()
