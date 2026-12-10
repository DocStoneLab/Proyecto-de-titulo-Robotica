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
CANDIDATOS_IP_YOLO = ['192.168.100.13', '192.168.100.89', '100.64.158.87', '10.122.232.242', '100.72.76.0']
SERVER_URL = f'http://{CANDIDATOS_IP_YOLO[0]}:5000/detect'

PUERTO_SENSORES = '/dev/ttyACM0'  # Arduino Sensores (Línea + Ultrasonido)
BAUD_SENSORES   = 115200

PUERTO_MOTORES  = '/dev/ttyUSB0'  # Arduino Motores + Stepper Cámara
BAUD_MOTORES    = 9600

# Corrección de cableado: True si al enviar 'd' el robot gira a la IZQUIERDA (y 'a' a la derecha).
# Se aplica en un solo lugar (enviar_motor), así teclas, escaneo, centrado y retorno quedan correctos.
INVERTIR_GIRO_CHASIS    = True
# --- Sensor de línea 5 canales HW-871 (S1=ExtIzq, S2=Izq, S3=Cen, S4=Der, S5=ExtDer) ---
# True si la barra HW-871 quedó montada al revés (invierte el orden [S1..S5] -> [S5..S1])
INVERTIR_SENSORES_LINEA = False
# Polaridad del HW-871. El script espera 1 = "veo la cinta" y 0 = "fuera de la cinta".
# True porque el HW-871 entrega 1 (se prende) con luz reflejada fuera de la cinta y 0 sobre la línea oscura.
INVERTIR_LOGICA_LINEA   = True
PESOS_SENSORES_LINEA    = (-2, -1, 0, 1, 2)  # Pesos para [S1..S5] (<0 izq, 0 centro, >0 der)
TIEMPO_MAX_SIN_LINEA_S  = 2.0       # Seguidor de línea: si no ve la cinta más que esto, se detiene (REPOSO)

# Etiquetas que cuentan como objetivo (deben coincidir con model.names del servidor YOLO).
# yolo11n_bastones_v2.pt -> 'white_cane' | yolo11n.pt (COCO) -> 'backpack'
CLASES_OBJETIVO         = ['white_cane', 'mochila', 'backpack']
ANCHO_IMAGEN            = 640
CENTRO_X_OBJETIVO       = 320
MARGEN_CENTRO_PX        = 35        # Tolerancia en px para considerar centrada la mochila en cámara
MARGEN_ALINEACION_PASOS = 25        # Tolerancia en pasos (~4.4°) para considerar alineado el chasis con la cámara
DISTANCIA_OBJETIVO_CM   = 20        # Distancia en cm para detenerse ante el objetivo (ultrasonido)
# --- Condición de llegada al objetivo (cámara YOLO y/o ultrasonido) ---
USAR_CAMARA_LLEGADA     = True      # True: frena y suena cuando el objeto se ve grande/cerca en la cámara
USAR_ULTRASONIDO_LLEGADA = True     # True: también frena y suena si el ultrasonido mide <= DISTANCIA_OBJETIVO_CM
UMBRAL_ALTURA_CERCA     = 0.65      # 65% de la altura de la imagen -> considerado cerca (sirve para bastón y mochila)
UMBRAL_AREA_CERCA       = 0.30      # 30% del área total de la imagen -> considerado cerca
FRAMES_CERCA_CAMARA     = 2         # Frames seguidos viendo el objeto cerca para confirmar llegada
DURACION_PULSO_GIRO_S   = 0.09      # Duración MÁXIMA de cada pulso de giro del chasis al alinear con YOLO
TIEMPO_PERDIDA_OBJETIVO = 4.5       # Segundos sin ver la mochila antes de retomar seguimiento de pista

# --- Suavizado de movimiento y video (ajustables) ---
DURACION_PULSO_MIN_S      = 0.04    # Pulso de giro más corto (cuando la mochila ya está casi centrada)
ASENTAMIENTO_S            = 0.12    # Espera tras un movimiento antes de confiar en un frame nuevo
VEL_STEPPER_PASOS_S       = 400     # Velocidad aprox. del 28BYJ-48 (pasos/s) para saber cuándo terminó de moverse
PASOS_CAMARA_POR_SEG_GIRO = 110     # Pasos de cámara equivalentes a 1 s de giro del chasis a VEL_GIRO_PCT (CALIBRAR)
ANCHO_ENVIO_YOLO          = 640     # Ancho de la imagen enviada al servidor (640 = resolución completa, 320 = más FPS)
CALIDAD_JPEG_ENVIO        = 85      # Calidad JPEG enviada al servidor (70 = más liviano, 90 = más nítido)
INTERVALO_BARRIDO_S       = 0.06    # Cada cuánto avanza el barrido de cámara (pasos chicos y frecuentes = más suave)

# --- Búsqueda y modo de operación ---
MODO_BUSQUEDA       = 'circuito'    # 'circuito' = cámara a la derecha + cuadrantes | 'escaneo' = barrer y girar | 'pista' = seguir línea y acercarse

# --- Circuito por cuadrantes (MODO_BUSQUEDA = 'circuito') ---
TOTAL_CUADRANTES          = 4       # Cantidad total de marcas transversales (cuadrantes) del circuito completo
POS_CAMARA_DERECHA_PASOS  = 450     # Posición fija de cámara mirando a la derecha (+450 ≈ 79° der; usa -450 si gira al revés)
COOLDOWN_CUADRANTE_S      = 1.0     # Tiempo mínimo entre dos marcas de cuadrante para evitar doble conteo
LECTURAS_CRUCE_MIN        = 2       # Lecturas seguidas con los 5 sensores en cinta (raw 00000 -> 11111) para sumar cuadrante
FRAMES_DETECCION_CIRCUITO = 2       # Frames seguidos viendo el objetivo para detenerse y reproducir el audio
PAUSA_TRAS_AUDIO_S        = 0.5     # Pequeña pausa tras terminar el audio antes de reanudar el circuito

# --- Búsqueda "mirar y luego girar" (ESCANEO) ---
POSICIONES_ESCANEO  = [-340, -230, -115, 0, 115, 230, 340]  # Paradas de la cámara en pasos (±60°, ~20° entre paradas)
ESPERA_MAX_POSICION = 1.5           # s máximos en cada parada si YOLO no responde
GIRO_ESCANEO_DIR    = 'd'           # Hacia dónde gira el chasis entre barridos
# --- Cámara fija ---
CAMARA_FIJA         = False          # True: el script NUNCA mueve el stepper de la cámara (se centra a mano).
                                    # La búsqueda y el centrado se hacen solo girando el chasis.
GIRO_ESCANEO_S      = 0.35          # Duración del giro del chasis entre miradas (CALIBRAR: ~30-40° con cámara fija)
PAUSA_TRAS_GIRO_S   = 0.6           # Espera tras el giro para que el chasis se detenga por completo
PAUSA_EN_POSICION_S = 0.6           # Tiempo mínimo que la cámara se queda quieta en cada parada

# --- Confirmación de detección durante el ESCANEO ---
TIEMPO_CONFIRMACION_S  = 1.0        # La mochila debe verse durante al menos este tiempo...
DETECCIONES_MINIMAS    = 3          # ...y en al menos esta cantidad de frames (tomados con todo quieto)
HUECO_MAX_DETECCION_S  = 0.8        # Si pasa más que esto sin verla, la confirmación vuelve a cero
ESPERA_TRAS_PERDIDA_S  = 1.5        # Tras una detección dudosa, esperar esto antes de seguir escaneando
ACCION_AL_CONFIRMAR    = 'acercarse'  # 'centrar' = quedar de frente al objeto y detenerse
                                    # 'acercarse' = quedar de frente y luego avanzar recto (solo ultrasonido)
                                    #               hasta DISTANCIA_OBJETIVO_CM
                                    # 'detenerse' = quedarse quieto apenas lo confirma (sin centrar)

# --- Avance final por ultrasonido (sin YOLO) ---
VEL_APROXIMACION_PCT   = 45         # PWM al avanzar hacia el objeto (el avance normal usa velocidad_pwm_pct)
VEL_APROX_LENTA_PCT    = 35         # PWM en el último tramo, cerca del objeto
ZONA_LENTA_CM          = 50         # Bajo esta distancia se usa VEL_APROX_LENTA_PCT
TIEMPO_MAX_AVANCE_S    = 20.0       # Seguridad: si no llega a DISTANCIA_OBJETIVO_CM en este tiempo, se detiene
TIEMPO_MAX_SIN_TLM_S   = 0.5        # Si el ultrasonido deja de enviar datos más que esto, frena hasta que vuelvan

# --- Centrado: cámara al frente y el robot gira de a pasos hasta tener el objeto al centro ---
PASO_GIRO_S            = 0.20     # Duración de cada paso de giro cuando el objeto está lejos del centro
PASO_GIRO_SIN_VER_S    = 0.35     # Paso más largo mientras el objeto aún no entra en la imagen
PASO_GIRO_FINO_S       = 0.12     # Duración del paso cuando el objeto ya está cerca del centro
PASO_GIRO_MINIMO_S     = 0.08     # Pulso más corto permitido (bajo esto los motores no alcanzan a arrancar)
UMBRAL_FINO_PX         = 100      # Bajo este error (px) se usan pasos finos
MARGEN_CENTRO_FINAL_PX = 30       # Error máximo (px) para considerar el objeto centrado
FRAMES_CENTRADO_OK     = 2        # Frames seguidos centrados para darlo por terminado
TIEMPO_SIN_VER_MAX_S   = 15.0     # Girando sin ver el objeto más que esto -> volver a buscar
TIEMPO_MAX_CENTRADO_S  = 30.0     # Si no logra centrar en este tiempo, vuelve a REPOSO
MAX_GIROS_ESCANEO   = 14            # Tras esta cantidad de giros sin encontrarla, vuelve a REPOSO (~1 vuelta completa)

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
    RECORRIDO_CIRCUITO   = "RECORRIDO_CIRCUITO"
    AVISO_EN_CIRCUITO    = "AVISO_EN_CIRCUITO"
    ESCANEO              = "ESCANEO"
    CENTRANDO            = "CENTRANDO"
    CENTRADO             = "CENTRADO"
    AVANZANDO_ULTRASONIDO = "AVANZANDO_ULTRASONIDO"
    SEGUIR_PISTA         = "SEGUIR_PISTA"
    ALINEANDO_MOCHILA    = "ALINEANDO_MOCHILA"
    AVANZANDO_A_MOCHILA  = "AVANZANDO_A_MOCHILA"
    EN_OBJETIVO_SONIDO   = "EN_OBJETIVO_SONIDO"
    RETORNO_A_PISTA      = "RETORNO_A_PISTA"

estado_actual = EstadoSistema.REPOSO

# Telemetría de sensores (HW-871 de 5 canales: [S1, S2, S3, S4, S5])
distancia_frente     = 999
historial_distancias = collections.deque(maxlen=5)
sensores_linea       = [0, 0, 0, 0, 0]  # [S1=ExtIzq, S2=Izq, S3=Cen, S4=Der, S5=ExtDer]
error_linea          = 0.0              # Promedio ponderado (-2.0 izq .. 0.0 centro .. +2.0 der)
t_sin_linea_desde    = 0.0              # Desde cuándo los 5 sensores no ven la cinta
ultima_dir_linea     = 'w'              # Memoria del último lado de línea visto ('a' o 'd') para curvas

# Estado del circuito por cuadrantes
cuadrante_actual             = 0        # Contador de marcas transversales cruzadas (0 .. TOTAL_CUADRANTES)
en_cruce_cuadrante           = False    # True mientras el robot sigue encima de una marca transversal
lecturas_cruce_seguidas      = 0        # Lecturas consecutivas con los 5 sensores detectando cinta
t_ultimo_cuadrante           = 0.0      # Timestamp del último incremento de cuadrante
objetivo_encontrado_en_vuelta = False   # Evita reproducir el audio repetidamente sobre el mismo objetivo
cuadrante_objetivo           = None     # Cuadrante donde se detectó el objetivo en la vuelta actual
frames_det_circuito          = 0        # Frames consecutivos viendo el objetivo en RECORRIDO_CIRCUITO

# Variables para interfaz en vivo (Dashboard)
ultima_voz_escuchada    = "(esperando comando...)"
ultimo_comando_chasis   = ' '
ultimo_cmd_enviado_ser  = None
t_ultimo_envio_motor    = 0.0
control_manual_activo   = False     # Permite mover con W/A/S/D en REPOSO sin ser pisado por el lazo
velocidad_pwm_pct       = 60        # Velocidad PWM sincronizada con VELOCIDAD_NORMAL (60%) en Arduino Motores
t_fin_pulso_giro        = 0.0       # Timestamp en que debe terminar el pulso corto de giro en alineación
ultimo_comando_stepper  = "Centrado (0)" if not CAMARA_FIJA else "FIJA (movimiento desactivado en el script)"
pos_stepper_actual      = 0
LIMITE_PAN_PASOS        = 450
estado_switch_hardware  = "Desconocido"
dir_stepper_barrido     = 1
t_ultimo_barrido        = 0.0
PASO_BARRIDO            = 5         # Pasos por incremento durante el barrido en pista (~0.9°)
LIMITE_BARRIDO_PASOS    = 142       # ±25° de barrido suave (142 pasos del 28BYJ-48)
info_mochila            = {'detectada': False, 'center_x': 0, 'error_x': 0, 'conf': 0.0, 'altura_pct': 0.0, 'area_pct': 0.0, 'cerca_camara': False}
frames_cerca_camara     = 0         # Frames consecutivos viendo el objetivo cerca por cámara
ultimo_evento_teclado   = "Esperando tecla..."
ultimo_evento_sistema   = "Sistema iniciado en REPOSO"
t_ultima_deteccion      = 0.0       # Timestamp del último fotograma donde se vio la mochila
t_ultimo_track          = 0.0       # Timestamp del último ajuste de seguimiento de cámara
signo_tracking          = 1         # Sentido de corrección visual (+1 normal, -1 invertido)
t_captura_analizada     = 0.0       # t_captura del último frame que YOLO ya respondió
esc_fase                = 'camara'  # 'camara' | 'espera_giro'
esc_idx                 = 0
esc_objetivo            = None
esc_t_inicio            = 0.0
esc_giros               = 0
esc_posiciones          = list(POSICIONES_ESCANEO)
conf_t_inicio           = 0.0       # Inicio de la racha de detecciones en confirmación
conf_t_ultima           = 0.0       # Última detección contada en la racha
conf_cuenta             = 0         # Frames con mochila en la racha actual
cen_lado                = 'd'       # Hacia dónde girar si el objeto no se ve (lado donde estaba)
cen_ok                  = 0         # Frames seguidos centrados
cen_pasos               = 0         # Pasos de giro dados en el centrado actual
cen_t_inicio            = 0.0
cen_t_visto             = 0.0       # Última vez que se vio el objeto durante el centrado
cen_t_frame_usado       = 0.0       # Último frame ya usado para decidir un paso
cen_err_antes           = None      # Error (px) visto antes del último paso
cen_cruces              = 0         # Veces que se pasó al otro lado (agranda un poco el margen para no oscilar)
cen_escala              = 1.0       # Multiplica la duración de los pasos: baja si se pasa, sube si no se mueve
resultado_frame         = (0.0, False, 0)  # (t_captura, detectado, error_x) del último frame analizado por YOLO
pwm_enviado_pct         = None      # Último PWM enviado al Arduino (para alternar entre avance y giro)
t_imagen_estable        = 0.0       # Frames capturados antes de este instante muestran cámara/chasis en movimiento

# Último frame de cámara (lo actualiza hilo_captura_camara)
frame_lock      = threading.Lock()
ultimo_frame    = None
t_ultimo_frame  = 0.0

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
    errores = []
    for ip in CANDIDATOS_IP_YOLO:
        base_url = f"http://{ip}:5000"
        detect_url = f"{base_url}/detect"
        try:
            res = requests.get(f"{base_url}/", timeout=1.2)
            if res.status_code in [200, 404, 405]:
                SERVER_URL = detect_url
                return True, f"En línea ({base_url})"
        except Exception as e:
            errores.append(f"{ip}: {type(e).__name__}")
        try:
            res = requests.post(detect_url, timeout=1.2)
            SERVER_URL = detect_url
            return True, f"En línea ({detect_url})"
        except Exception:
            pass
    return False, "Sin respuesta :5000 -> " + "; ".join(errores)

def actualizar_estado_servidor(ok, msg):
    global hw_servidor_ok, msg_servidor
    if ok and not hw_servidor_ok:
        log_evento(f"🌐 Servidor YOLO conectado: {SERVER_URL}")
    hw_servidor_ok, msg_servidor = ok, msg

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
    global pwm_enviado_pct
    ahora = time.time()
    ultimo_comando_chasis = cmd

    # Velocidad según el comando: aproximación final por ultrasonido más lenta en dos tramos;
    # el resto (avance 'w'/'s' y giros 'a'/'d') respeta velocidad_pwm_pct (+/-) sin resetear a 50%
    if cmd == 'w' and estado_actual == EstadoSistema.AVANZANDO_ULTRASONIDO:
        pct_deseado = VEL_APROX_LENTA_PCT if distancia_frente < ZONA_LENTA_CM else VEL_APROXIMACION_PCT
    else:
        pct_deseado = velocidad_pwm_pct

    # Solo transmitir por UART si cambió el comando o la velocidad, si se fuerza, o como keepalive cada 0.4s
    if (not forzar and cmd == ultimo_cmd_enviado_ser and (ahora - t_ultimo_envio_motor < 0.4)
            and (cmd == ' ' or pct_deseado == pwm_enviado_pct)):
        return

    with lock_motores:
        if ser_motores and ser_motores.is_open:
            try:
                if cmd != ' ' and pct_deseado != pwm_enviado_pct:
                    ser_motores.write(f"V{int(round(pct_deseado * 255 / 100))}\n".encode())
                    pwm_enviado_pct = pct_deseado
                cmd_hw = {'a': 'd', 'd': 'a'}.get(cmd, cmd) if INVERTIR_GIRO_CHASIS else cmd
                ser_motores.write(cmd_hw.encode())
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
    global velocidad_pwm_pct, pwm_enviado_pct
    velocidad_pwm_pct = max(20, min(100, int(nuevo_pct)))
    val_255 = int(round(velocidad_pwm_pct * 255 / 100))
    enviar_comando_aux_motores(f"V{val_255}")
    pwm_enviado_pct = velocidad_pwm_pct
    log_evento(f"⚡ Velocidad PWM: {velocidad_pwm_pct}% (V{val_255})")

def girar_chasis_pulso(direccion, duracion_s=DURACION_PULSO_GIRO_S):
    """
    Activa un giro corto del chasis ('a' o 'd') durante `duracion_s` segundos.
    El hilo de control a 50 Hz frenará automáticamente el chasis al cumplirse `t_fin_pulso_giro`.
    Además registra el giro neto para el contragiro de retorno.
    """
    global t_fin_pulso_giro, direccion_giro_inicial, giro_neto_segundos, t_imagen_estable
    ahora = time.time()
    # Si ya está ejecutando un pulso de giro, no acumular otro encima
    if ahora < t_fin_pulso_giro:
        return False

    if direccion_giro_inicial == ' ':
        direccion_giro_inicial = direccion

    if direccion == 'd':
        giro_neto_segundos += duracion_s
    elif direccion == 'a':
        giro_neto_segundos -= duracion_s

    t_fin_pulso_giro = ahora + duracion_s
    t_imagen_estable = max(t_imagen_estable, ahora + duracion_s + ASENTAMIENTO_S)
    enviar_motor(direccion, forzar=True)
    return True

def mover_stepper(steps):
    global ultimo_comando_stepper, pos_stepper_actual, t_imagen_estable
    if CAMARA_FIJA:
        ultimo_comando_stepper = "FIJA (movimiento desactivado en el script)"
        return
    if steps == 0:
        return

    target_pos = max(-LIMITE_PAN_PASOS, min(LIMITE_PAN_PASOS, pos_stepper_actual + steps))
    effective_steps = target_pos - pos_stepper_actual
    if effective_steps == 0:
        return
    t_imagen_estable = max(t_imagen_estable,
                           time.time() + abs(effective_steps) / VEL_STEPPER_PASOS_S + ASENTAMIENTO_S)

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
    global pos_stepper_actual, ultimo_comando_stepper, t_imagen_estable
    if CAMARA_FIJA:
        ultimo_comando_stepper = "FIJA (movimiento desactivado en el script)"
        return
    t_imagen_estable = max(t_imagen_estable,
                           time.time() + abs(pos_stepper_actual) / VEL_STEPPER_PASOS_S + ASENTAMIENTO_S)
    with lock_motores:
        if ser_motores and ser_motores.is_open:
            try:
                ser_motores.write(b"C\n")
                ser_motores.flush()
            except Exception:
                pass
    pos_stepper_actual = 0
    ultimo_comando_stepper = f"Centrado (0) (enviado a {puerto_motores_asignado})"

def apuntar_camara_derecha():
    """Deja la cámara apuntando a la derecha (POS_CAMARA_DERECHA_PASOS) para modo circuito."""
    if CAMARA_FIJA:
        return
    delta = POS_CAMARA_DERECHA_PASOS - pos_stepper_actual
    if delta != 0:
        mover_stepper(delta)

# ==========================================
# HILO 1: LECTURA DE ARDUINO SENSORES (25 Hz)
# ==========================================
def hilo_lectura_sensores():
    global distancia_frente, sensores_linea, error_linea, ultima_dir_linea
    global running, alerta_sensores_mostrada, paquetes_sensores, t_ultimo_tlm
    global estado_actual, cuadrante_actual, en_cruce_cuadrante, lecturas_cruce_seguidas, t_ultimo_cuadrante
    while running:
        if ser_sensores and ser_sensores.is_open:
            try:
                linea = ser_sensores.readline().decode('utf-8', errors='ignore').strip()
                if "TLM:" in linea:
                    idx = linea.find("TLM:")
                    partes = linea[idx+4:].split(',')
                    if len(partes) >= 4:
                        try:
                            dist_raw = int(partes[0].strip())
                            if len(partes) >= 6:
                                # Formato HW-871 (5 canales): TLM:<dist>,<s1>,<s2>,<s3>,<s4>,<s5>
                                lecturas = [1 if int(partes[i].strip()) else 0 for i in range(1, 6)]
                                if INVERTIR_LOGICA_LINEA:
                                    lecturas = [1 - v for v in lecturas]
                            else:
                                # Compatibilidad con formato anterior de 3 sensores: [0, izq, cen, der, 0]
                                tres = [1 if int(partes[i].strip()) else 0 for i in range(1, 4)]
                                if INVERTIR_LOGICA_LINEA:
                                    tres = [1 - v for v in tres]
                                lecturas = [0, tres[0], tres[1], tres[2], 0]
                            if INVERTIR_SENSORES_LINEA:
                                lecturas.reverse()
                            sensores_linea = lecturas

                            # Calcular error ponderado y recordar última desviación lateral para curvas
                            activos = sum(lecturas)
                            if activos > 0:
                                err = sum(v * w for v, w in zip(lecturas, PESOS_SENSORES_LINEA)) / activos
                                error_linea = err
                                if err < 0:
                                    ultima_dir_linea = 'a'
                                elif err > 0:
                                    ultima_dir_linea = 'd'
                                elif lecturas[2]:
                                    ultima_dir_linea = 'w'

                            # Conteo de cuadrantes en modo circuito: los 5 sensores sobre cinta cruzada
                            # (HW-871 raw 0,0,0,0,0 -> 1,1,1,1,1 tras INVERTIR_LOGICA_LINEA = True)
                            if estado_actual == EstadoSistema.RECORRIDO_CIRCUITO:
                                ahora_tlm = time.time()
                                if all(lecturas):
                                    lecturas_cruce_seguidas += 1
                                    if (not en_cruce_cuadrante
                                            and lecturas_cruce_seguidas >= LECTURAS_CRUCE_MIN
                                            and (ahora_tlm - t_ultimo_cuadrante >= COOLDOWN_CUADRANTE_S)):
                                        en_cruce_cuadrante = True
                                        t_ultimo_cuadrante = ahora_tlm
                                        cuadrante_actual += 1
                                        if cuadrante_actual >= TOTAL_CUADRANTES:
                                            enviar_motor(' ', forzar=True)
                                            estado_actual = EstadoSistema.REPOSO
                                            resumen = (f"Objetivo en C{cuadrante_objetivo}"
                                                       if cuadrante_objetivo is not None else "Sin objetivo")
                                            log_evento(f"🏁 Circuito completado ({cuadrante_actual}/{TOTAL_CUADRANTES}) - {resumen}")
                                        else:
                                            log_evento(f"📍 Cuadrante {cuadrante_actual}/{TOTAL_CUADRANTES}")
                                else:
                                    lecturas_cruce_seguidas = 0
                                    if en_cruce_cuadrante and sum(lecturas) <= 3:
                                        en_cruce_cuadrante = False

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
                            if USAR_ULTRASONIDO_LLEGADA and estado_actual in (EstadoSistema.AVANZANDO_A_MOCHILA,
                                                                              EstadoSistema.AVANZANDO_ULTRASONIDO):
                                if 0 < distancia_frente <= DISTANCIA_OBJETIVO_CM:
                                    notificar_llegada_mochila(f"Ultrasonido ({distancia_frente} cm <= {DISTANCIA_OBJETIVO_CM} cm)")

                        except ValueError:
                            pass
                elif USAR_ULTRASONIDO_LLEGADA and "EVT:OBJETIVO_10CM" in linea and estado_actual in (EstadoSistema.AVANZANDO_A_MOCHILA,
                                                                                                     EstadoSistema.AVANZANDO_ULTRASONIDO):
                    # Antes se aceptaba en cualquier estado: algo a <10 cm en REPOSO o en pista disparaba la alerta
                    notificar_llegada_mochila("Evento Arduino <= 10 cm")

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
                    if "POS:" in linea and not CAMARA_FIJA:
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

        # Corte de pulsos de giro (alineación o escaneo) en cualquier estado
        if t_fin_pulso_giro > 0 and ahora >= t_fin_pulso_giro:
            t_fin_pulso_giro = 0.0
            enviar_motor(' ', forzar=True)

        # 1. Estado REPOSO
        if estado_actual == EstadoSistema.REPOSO:
            if not control_manual_activo:
                enviar_motor(' ')

        # 1C. RECORRIDO_CIRCUITO: sigue la línea con HW-871, cámara fija a la derecha y cuenta cuadrantes
        elif estado_actual == EstadoSistema.RECORRIDO_CIRCUITO:
            ejecutar_seguimiento_linea()

        # 1D. AVISO_EN_CIRCUITO: detenido reproduciendo audio tras detectar objetivo; luego reanuda circuito
        elif estado_actual == EstadoSistema.AVISO_EN_CIRCUITO:
            enviar_motor(' ')

        # 0. AVANZANDO_ULTRASONIDO: recto hacia el objeto (se detiene por cámara y/o ultrasonido)
        elif estado_actual == EstadoSistema.AVANZANDO_ULTRASONIDO:
            if USAR_ULTRASONIDO_LLEGADA and (0 < distancia_frente <= DISTANCIA_OBJETIVO_CM):
                notificar_llegada_mochila(f"Ultrasonido ({distancia_frente} cm <= {DISTANCIA_OBJETIVO_CM} cm)")
            elif ahora - tiempo_avance_inicio > TIEMPO_MAX_AVANCE_S:
                enviar_motor(' ', forzar=True)
                estado_actual = EstadoSistema.REPOSO
                log_evento(f"⚠️ No llegó al objetivo en {TIEMPO_MAX_AVANCE_S:.0f}s: REPOSO")
            elif USAR_ULTRASONIDO_LLEGADA and not USAR_CAMARA_LLEGADA and (ahora - t_ultimo_tlm > TIEMPO_MAX_SIN_TLM_S):
                enviar_motor(' ', forzar=True)
                log_evento("⚠️ Sin datos del ultrasonido: avance en pausa")
            else:
                enviar_motor('w')

        # 1A. CENTRADO: quieto de frente al objeto
        elif estado_actual == EstadoSistema.CENTRADO:
            if t_fin_pulso_giro == 0.0:
                enviar_motor(' ')

        # 1A'. CENTRANDO: el bucle YOLO decide; aquí solo se controla pérdida y tiempo máximo
        elif estado_actual == EstadoSistema.CENTRANDO:
            if t_fin_pulso_giro == 0.0:
                enviar_motor(' ')
            paso_centrado(ahora)
            if estado_actual != EstadoSistema.CENTRANDO:
                pass
            elif ahora - cen_t_visto > TIEMPO_SIN_VER_MAX_S:
                reanudar_busqueda("🔍 Objeto perdido al centrar: retomando búsqueda")
            elif ahora - cen_t_inicio > TIEMPO_MAX_CENTRADO_S:
                enviar_motor(' ', forzar=True)
                estado_actual = EstadoSistema.REPOSO
                log_evento("⚠️ No se logró centrar a tiempo: REPOSO")

        # 1B. Estado ESCANEO (barrer cámara, si no la ve girar el chasis un tramo, repetir)
        elif estado_actual == EstadoSistema.ESCANEO:
            paso_escaneo(ahora)

        # 2. Estado SEGUIR_PISTA (Seguidor de línea + Barrido suave de cámara)
        elif estado_actual == EstadoSistema.SEGUIR_PISTA:
            # Si se vio la mochila hace menos de 1.2s, pausar avance en pista para confirmar y alinear
            if ahora - t_ultima_deteccion > 1.2:
                ejecutar_seguimiento_linea()
            else:
                enviar_motor(' ')

            # Barrido automático de cámara (±25°) si no se ha visto la mochila en los últimos 2.0s
            if (ahora - t_ultima_deteccion > 2.0) and (ahora - t_ultimo_barrido >= INTERVALO_BARRIDO_S):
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
            # Si se perdió de vista la mochila por completo durante más de TIEMPO_PERDIDA_OBJETIVO
            if ahora - t_ultima_deteccion > TIEMPO_PERDIDA_OBJETIVO:
                reanudar_busqueda("🔍 Mochila perdida de vista: retomando búsqueda")

        # 4. Estado AVANZANDO_A_MOCHILA (Verificación continua de ultrasonido y pérdida de objetivo)
        elif estado_actual == EstadoSistema.AVANZANDO_A_MOCHILA:
            if USAR_ULTRASONIDO_LLEGADA and (0 < distancia_frente <= DISTANCIA_OBJETIVO_CM):
                notificar_llegada_mochila(f"Ultrasonido ({distancia_frente} cm <= {DISTANCIA_OBJETIVO_CM} cm)")
            elif ahora - t_ultima_deteccion > 1.2:
                enviar_motor(' ')
                if ahora - t_ultima_deteccion > TIEMPO_PERDIDA_OBJETIVO:
                    reanudar_busqueda("🔍 Objetivo perdido al avanzar: retomando búsqueda")
                else:
                    log_evento("⚠️ Objetivo fuera de visión, chasis en pausa")

        time.sleep(0.02)

# ==========================================
# HILO 2: RECONOCIMIENTO DE VOZ
# ==========================================
def iniciar_busqueda():
    global estado_actual, control_manual_activo, direccion_giro_inicial, giro_neto_segundos
    global tiempo_avance_inicio, tiempo_avance_total, frames_cerca_camara
    global cuadrante_actual, en_cruce_cuadrante, lecturas_cruce_seguidas, t_ultimo_cuadrante
    global objetivo_encontrado_en_vuelta, cuadrante_objetivo, frames_det_circuito
    control_manual_activo        = False
    direccion_giro_inicial       = ' '
    giro_neto_segundos           = 0.0
    tiempo_avance_inicio         = 0.0
    tiempo_avance_total          = 0.0
    frames_cerca_camara          = 0
    cuadrante_actual             = 0
    en_cruce_cuadrante           = all(sensores_linea)  # Si parte encima de la marca inicial, no la cuenta al salir
    lecturas_cruce_seguidas      = 0
    t_ultimo_cuadrante           = time.time()
    objetivo_encontrado_en_vuelta = False
    cuadrante_objetivo           = None
    frames_det_circuito          = 0
    if MODO_BUSQUEDA == 'circuito':
        apuntar_camara_derecha()
        log_evento(f"🚀 Recorrido de circuito iniciado (0/{TOTAL_CUADRANTES} cuadrantes)")
    else:
        log_evento("🚀 Búsqueda de mochila iniciada")
    threading.Thread(target=sonar_conexion, daemon=True).start()
    reiniciar_escaneo()
    estado_actual = estado_busqueda()

def estado_busqueda():
    """Estado de búsqueda según MODO_BUSQUEDA."""
    if MODO_BUSQUEDA == 'circuito':
        return EstadoSistema.RECORRIDO_CIRCUITO
    return EstadoSistema.ESCANEO if MODO_BUSQUEDA == 'escaneo' else EstadoSistema.SEGUIR_PISTA

def activar_aviso_en_circuito():
    """Detiene el robot, reproduce el audio de alerta y luego reanuda el circuito hasta el inicio."""
    global estado_actual, objetivo_encontrado_en_vuelta, cuadrante_objetivo, frames_det_circuito
    if estado_actual != EstadoSistema.RECORRIDO_CIRCUITO:
        return
    objetivo_encontrado_en_vuelta = True
    cuadrante_objetivo = cuadrante_actual
    frames_det_circuito = 0
    estado_actual = EstadoSistema.AVISO_EN_CIRCUITO
    enviar_motor(' ', forzar=True)
    log_evento(f"🎯 Objetivo visto en cuadrante {cuadrante_actual}/{TOTAL_CUADRANTES}! Reproduciendo audio...")

    def _sonar_y_continuar():
        global estado_actual
        try:
            sonar_alerta()
            time.sleep(PAUSA_TRAS_AUDIO_S)
        finally:
            if running and estado_actual == EstadoSistema.AVISO_EN_CIRCUITO:
                estado_actual = EstadoSistema.RECORRIDO_CIRCUITO
                log_evento(f"▶️ Continuando circuito hacia el inicio ({cuadrante_actual}/{TOTAL_CUADRANTES})")

    threading.Thread(target=_sonar_y_continuar, daemon=True).start()

def reiniciar_escaneo():
    global esc_fase, esc_idx, esc_objetivo, esc_giros, esc_posiciones
    global conf_t_inicio, conf_t_ultima, conf_cuenta
    conf_t_inicio = conf_t_ultima = 0.0
    conf_cuenta = 0
    esc_fase = 'camara'
    esc_idx = 0
    esc_objetivo = None
    esc_giros = 0
    # Cámara fija: una sola "parada" al frente; entre miradas gira el chasis
    esc_posiciones = [0] if CAMARA_FIJA else list(POSICIONES_ESCANEO)

def reanudar_busqueda(motivo):
    """Vuelve al estado de búsqueda configurado (tras perder la mochila)."""
    global estado_actual
    enviar_motor(' ', forzar=True)
    reiniciar_escaneo()
    if MODO_BUSQUEDA != 'escaneo':
        centrar_camara()
    estado_actual = estado_busqueda()
    log_evento(motivo)

def paso_escaneo(ahora):
    """
    Máquina de estados del ESCANEO (se llama a 50 Hz desde hilo_control_navegacion):
      1. 'camara': la cámara se detiene en cada posición y espera a que YOLO analice
         un frame tomado con todo quieto. Si en alguna la ve, el bucle principal toma el control.
      2. Si recorrió todas las posiciones sin verla: gira el chasis un tramo ('espera_giro')
         y repite el barrido en sentido contrario.
    """
    global esc_fase, esc_idx, esc_objetivo, esc_t_inicio, esc_giros, esc_posiciones, estado_actual

    # Mochila vista hace poco: congelar cámara y chasis mientras se confirma la detección
    if ahora - t_ultima_deteccion < ESPERA_TRAS_PERDIDA_S:
        if t_fin_pulso_giro == 0.0:
            enviar_motor(' ')
        return

    if esc_fase == 'camara':
        if t_fin_pulso_giro == 0.0:
            enviar_motor(' ')
        if esc_objetivo is None:
            if esc_idx >= len(esc_posiciones):
                # Barrido completo sin verla: girar el chasis un tramo
                if esc_giros >= MAX_GIROS_ESCANEO:
                    enviar_motor(' ', forzar=True)
                    centrar_camara()
                    estado_actual = EstadoSistema.REPOSO
                    log_evento(f"❓ Mochila no encontrada tras {esc_giros} giros: REPOSO")
                    return
                if girar_chasis_pulso(GIRO_ESCANEO_DIR, GIRO_ESCANEO_S):
                    esc_giros += 1
                    esc_fase = 'espera_giro'
                    esc_t_inicio = ahora
                    log_evento(f"↻ Escaneo: giro de chasis {esc_giros}/{MAX_GIROS_ESCANEO}")
                return
            esc_objetivo = esc_posiciones[esc_idx]
            mover_stepper(esc_objetivo - pos_stepper_actual)
            esc_t_inicio = ahora
        else:
            # Pasar a la siguiente posición cuando YOLO ya analizó un frame tomado con la cámara quieta
            frame_ok = (t_captura_analizada >= t_imagen_estable) and (ahora - esc_t_inicio >= PAUSA_EN_POSICION_S)
            listo = frame_ok or (ahora - esc_t_inicio > max(ESPERA_MAX_POSICION, PAUSA_EN_POSICION_S))
            if listo:
                esc_idx += 1
                esc_objetivo = None

    elif esc_fase == 'espera_giro':
        if t_fin_pulso_giro == 0.0 and ahora - esc_t_inicio >= GIRO_ESCANEO_S + PAUSA_TRAS_GIRO_S:
            esc_posiciones.reverse()   # barrer de vuelta desde donde quedó la cámara
            esc_idx = 0
            esc_objetivo = None
            esc_fase = 'camara'

def confirmar_deteccion_escaneo():
    """
    Se llama desde el bucle YOLO cada vez que un frame estable muestra la mochila en ESCANEO.
    Solo detiene la búsqueda si la mochila se ve de forma sostenida (evita falsos positivos de 1 frame).
    """
    global conf_t_inicio, conf_t_ultima, conf_cuenta, estado_actual
    ahora = time.time()
    if conf_cuenta == 0 or ahora - conf_t_ultima > HUECO_MAX_DETECCION_S:
        conf_t_inicio = ahora
        conf_cuenta = 0
    conf_cuenta += 1
    conf_t_ultima = ahora

    if conf_cuenta >= DETECCIONES_MINIMAS and ahora - conf_t_inicio >= TIEMPO_CONFIRMACION_S:
        enviar_motor(' ', forzar=True)
        conf_cuenta = 0
        if ACCION_AL_CONFIRMAR == 'detenerse':
            estado_actual = EstadoSistema.REPOSO   # En REPOSO la cámara sigue apuntando a la mochila
            log_evento("✅ Mochila confirmada: búsqueda detenida")
        else:
            iniciar_centrado()
        threading.Thread(target=sonar_conexion, daemon=True).start()
    else:
        log_evento(f"👀 Confirmando mochila... ({conf_cuenta}/{DETECCIONES_MINIMAS}, "
                   f"{ahora - conf_t_inicio:.1f}/{TIEMPO_CONFIRMACION_S:.1f}s)")

def iniciar_centrado():
    """Tras confirmar el objeto: cámara al frente y el robot girará hacia el lado donde estaba."""
    global estado_actual, cen_lado, cen_ok, cen_pasos, cen_t_inicio, cen_t_visto, cen_t_frame_usado
    enviar_motor(' ', forzar=True)
    # Lado del objeto respecto al chasis: según hacia dónde apunta la cámara (o el error en imagen)
    if abs(pos_stepper_actual) > 10:
        cen_lado = 'd' if pos_stepper_actual > 0 else 'a'
    else:
        cen_lado = 'd' if info_mochila['error_x'] * signo_tracking > 0 else 'a'
    global cen_err_antes, cen_cruces
    cen_cruces = 0
    cen_ok = 0
    cen_pasos = 0
    cen_err_antes = None
    cen_t_inicio = cen_t_visto = time.time()
    cen_t_frame_usado = 0.0
    centrar_camara()
    estado_actual = EstadoSistema.CENTRANDO
    log_evento(f"🎯 Centrando: cámara al frente, robot gira a la {'DERECHA' if cen_lado == 'd' else 'IZQUIERDA'}")

def objetivo_centrado_listo():
    global estado_actual, tiempo_avance_inicio
    enviar_motor(' ', forzar=True)
    if ACCION_AL_CONFIRMAR == 'acercarse':
        estado_actual = EstadoSistema.AVANZANDO_ULTRASONIDO
        tiempo_avance_inicio = time.time()
        log_evento(f"✅ De frente al objetivo ({cen_pasos} pasos): avanzando por ultrasonido")
    else:
        estado_actual = EstadoSistema.CENTRADO
        log_evento(f"✅ Robot centrado de frente al objetivo ({cen_pasos} pasos)")
        threading.Thread(target=sonar_alerta, daemon=True).start()

def paso_centrado(ahora):
    """
    Llamado a 50 Hz en estado CENTRANDO. Ciclo: dar un paso de giro -> esperar a que el robot
    se detenga -> mirar UN frame nuevo -> decidir el siguiente paso.
      - Objeto visible y centrado (2 frames seguidos)  -> listo.
      - Objeto visible pero descentrado                -> paso hacia el lado del objeto
                                                          (fino si está cerca del centro).
      - Objeto no visible                              -> paso hacia el último lado conocido.
    """
    global cen_ok, cen_pasos, cen_lado, cen_t_visto, cen_t_frame_usado, cen_err_antes, cen_escala, cen_cruces
    if t_fin_pulso_giro != 0.0:
        return                                   # Paso en curso
    t_frame, visto, err = resultado_frame
    if t_frame < t_imagen_estable or t_frame <= cen_t_frame_usado:
        return                                   # Esperar un frame tomado con todo quieto
    cen_t_frame_usado = t_frame

    if visto:
        cen_t_visto = ahora
        e = err * signo_tracking
        # Ajustar el largo de los pasos según el efecto del paso anterior
        if cen_err_antes is not None:
            if err * cen_err_antes < 0 and abs(err) > MARGEN_CENTRO_FINAL_PX:
                cen_cruces += 1
                cen_escala = max(0.5, cen_escala * 0.6)      # Se pasó al otro lado: pasos más cortos
            elif abs(err) > abs(cen_err_antes) - 5:
                cen_escala = min(2.0, cen_escala * 1.5)       # Casi no se movió: pasos más largos
        cen_err_antes = None
        # Si el paso mínimo es demasiado grueso para el margen, tolerar un poco más tras cada cruce
        margen = MARGEN_CENTRO_FINAL_PX * min(3.0, 1.0 + 0.5 * cen_cruces)
        if abs(err) <= margen:
            cen_ok += 1
            if cen_ok >= FRAMES_CENTRADO_OK:
                objetivo_centrado_listo()
            return
        cen_ok = 0
        cen_lado = 'd' if e > 0 else 'a'
        dur = (PASO_GIRO_FINO_S if abs(err) < UMBRAL_FINO_PX else PASO_GIRO_S) * cen_escala
        dur = max(PASO_GIRO_MINIMO_S, dur)
        cen_err_antes = err
        detalle = f"objeto a {err:+d} px"
    else:
        cen_ok = 0
        cen_err_antes = None
        dur = PASO_GIRO_SIN_VER_S
        detalle = "objeto fuera de imagen"

    if girar_chasis_pulso(cen_lado, dur):
        cen_pasos += 1
        log_evento(f"↻ Centrando paso {cen_pasos}: {detalle}, giro {'DER' if cen_lado == 'd' else 'IZQ'} {dur:.2f}s")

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
            if estado_actual in (EstadoSistema.REPOSO, EstadoSistema.CENTRADO):
                if any(frase in texto for frase in TRIGGER_VOZ_BUSCAR):
                    iniciar_busqueda()

            # 2. En cualquier momento de la búsqueda o en el objetivo: escuchar 'listo', 'para', 'stop'
            elif estado_actual in [
                EstadoSistema.RECORRIDO_CIRCUITO,
                EstadoSistema.AVISO_EN_CIRCUITO,
                EstadoSistema.ESCANEO,
                EstadoSistema.CENTRANDO,
                EstadoSistema.CENTRADO,
                EstadoSistema.AVANZANDO_ULTRASONIDO,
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
            elif cmd == 'z' and not CAMARA_FIJA:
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
def notificar_llegada_mochila(motivo=None):
    global estado_actual, tiempo_avance_total, frames_cerca_camara
    if estado_actual == EstadoSistema.EN_OBJETIVO_SONIDO:
        return
    estado_actual = EstadoSistema.EN_OBJETIVO_SONIDO
    frames_cerca_camara = 0
    enviar_motor(' ', forzar=True)
    if tiempo_avance_inicio > 0:
        tiempo_avance_total = time.time() - tiempo_avance_inicio
    detalle = motivo if motivo else f"<= {DISTANCIA_OBJETIVO_CM} cm, medido {distancia_frente} cm"
    log_evento(f"🎯 Objetivo alcanzado ({detalle})")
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
            if any(sensores_linea):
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
                # Si a mitad del contragiro el sensor central (S3) ya enganchó la cinta tras al menos 200ms, parar
                if (time.time() - t_giro_ini > 0.20) and sensores_linea[2]:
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
    Lógica de seguimiento de pista a 50 Hz para barra HW-871 de 5 canales (S1..S5),
    usando error ponderado y memoria de última dirección lateral para recuperar
    curvas cerradas cuando los 5 sensores leen (0, 0, 0, 0, 0).
    """
    global t_sin_linea_desde, estado_actual
    s = sensores_linea
    activos = sum(s)

    if activos > 0:
        t_sin_linea_desde = 0.0
        err = sum(v * w for v, w in zip(s, PESOS_SENSORES_LINEA)) / activos
        if err < 0:
            enviar_motor('a')
        elif err > 0:
            enviar_motor('d')
        else:
            enviar_motor('w')          # Centrado (00100), cruce (11111 / 01110) o bifurcación (10001)
    else:
        # Ningún sensor ve la línea (0,0,0,0,0): recuperar hacia el último borde detectado, con límite de tiempo
        ahora = time.time()
        if t_sin_linea_desde == 0.0:
            t_sin_linea_desde = ahora
        if ahora - t_sin_linea_desde > TIEMPO_MAX_SIN_LINEA_S:
            enviar_motor(' ', forzar=True)
            estado_actual = EstadoSistema.REPOSO
            t_sin_linea_desde = 0.0
            log_evento(f"⚠️ Cinta perdida por más de {TIEMPO_MAX_SIN_LINEA_S:.0f}s: REPOSO")
        else:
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

    # 1. Sensor de línea 5 canales (HW-871: S1=ExtIzq .. S3=Cen .. S5=ExtDer)
    s = sensores_linea
    s_syms = " ".join("■" if v else "□" for v in s)
    s_bits = "".join(str(v) for v in s)

    if paquetes_sensores > 0 and (time.time() - t_ultimo_tlm < 1.0):
        flujo_str = f"Activo ({paquetes_sensores})"
    elif paquetes_sensores > 0:
        flujo_str = "⚠️ Señal perdida"
    else:
        flujo_str = "❌ Sin datos (USB)"

    linea_str = f"HW-871 [{s_syms}] ({s_bits}) | {flujo_str}"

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
    if estado_actual == EstadoSistema.AVANZANDO_ULTRASONIDO:
        tramo = f"LENTO {VEL_APROX_LENTA_PCT}%" if distancia_frente < ZONA_LENTA_CM else f"{VEL_APROXIMACION_PCT}%"
        vision_str = f"📏 Avance solo por ultrasonido: {distancia_frente} cm (meta {DISTANCIA_OBJETIVO_CM} cm, vel {tramo})"
    elif info_mochila['detectada']:
        alt_p = int(round(info_mochila.get('altura_pct', 0.0) * 100))
        area_p = int(round(info_mochila.get('area_pct', 0.0) * 100))
        cerca_tag = " [CERCA]" if info_mochila.get('cerca_camara') else ""
        vision_str = f"🎯 X={info_mochila['center_x']} Err={info_mochila['error_x']:+d}px | Alt={alt_p}% Área={area_p}%{cerca_tag}"
    else:
        if estado_actual == EstadoSistema.CENTRANDO:
            vision_str = f"🎯 Centrando (paso {cen_pasos}) - objeto fuera de imagen, girando {'DER' if cen_lado == 'd' else 'IZQ'}"
        elif estado_actual == EstadoSistema.ESCANEO:
            vision_str = f"🔍 Escaneando... (parada {min(esc_idx + 1, len(esc_posiciones))}/{len(esc_posiciones)}, giros {esc_giros}/{MAX_GIROS_ESCANEO})"
        elif estado_actual == EstadoSistema.RECORRIDO_CIRCUITO:
            vision_str = f"🔍 Recorriendo circuito (cámara derecha, cuadrante {cuadrante_actual}/{TOTAL_CUADRANTES})"
        elif estado_actual == EstadoSistema.AVISO_EN_CIRCUITO:
            vision_str = f"🔔 Objetivo en C{cuadrante_objetivo}: reproduciendo audio..."
        elif estado_actual == EstadoSistema.SEGUIR_PISTA:
            vision_str = "🔍 Buscando... (Barrido de cámara ±25°)"
        elif estado_actual == EstadoSistema.REPOSO:
            vision_str = "⏸️ Sistema en reposo (esperando orden)"
        else:
            vision_str = "❌ No visible en este fotograma"

    # 5B. Porcentaje de la imagen ocupado por el objetivo (siempre visible para calibrar cercanía)
    if info_mochila['detectada']:
        alt_p = info_mochila.get('altura_pct', 0.0) * 100.0
        area_p = info_mochila.get('area_pct', 0.0) * 100.0
        if alt_p == 0.0 and area_p == 0.0:
            tam_str = "0.0% (reinicia/actualiza remote_yolo_script.py)"
        else:
            cerca_tag = " [CERCA]" if info_mochila.get('cerca_camara') else ""
            tam_str = (f"Área {area_p:4.1f}%/{int(UMBRAL_AREA_CERCA*100)}% | "
                       f"Alto {alt_p:4.1f}%/{int(UMBRAL_ALTURA_CERCA*100)}%{cerca_tag}")
    else:
        tam_str = "0.0% (sin objetivo en cámara)"

    # 5C. Cuadrante actual del circuito
    obj_cuad_str = f"Visto en C{cuadrante_objetivo}" if cuadrante_objetivo is not None else "Pendiente"
    cruce_tag = " [CRUCE]" if en_cruce_cuadrante else ""
    cuadrante_str = f"{cuadrante_actual} / {TOTAL_CUADRANTES}{cruce_tag} | Objetivo: {obj_cuad_str}"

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
        make_box_row(f"🧭 CUADRANTE      : {cuadrante_str}"),
        make_box_row(f"📏 ULTRASONIDO    : {dist_str}"),
        make_box_row(f"⚙️ MOTORES CHASIS : {motor_desc} | Vel PWM: {velocidad_pwm_pct}%"),
        make_box_row(f"🎥 CÁMARA (PAN)   : {stepper_str}"),
        make_box_row(f"🎯 VISIÓN YOLO    : {vision_str}"),
        make_box_row(f"📐 TAMAÑO OBJ     : {tam_str}"),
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
# HILO 4: CAPTURA CONTINUA DE CÁMARA
# ==========================================
def hilo_captura_camara():
    """
    Lee la cámara sin parar y deja siempre disponible el frame más reciente.
    Así el bucle YOLO nunca procesa frames viejos acumulados en el buffer
    (reemplaza el truco de cap.grab() x4).
    """
    global ultimo_frame, t_ultimo_frame, alerta_camara_mostrada
    cap = None
    while running:
        if cap is None or not cap.isOpened():
            cap = cv2.VideoCapture(0)
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))  # menos carga USB en la Pi
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, ANCHO_IMAGEN)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            if not cap.isOpened():
                alerta_camara_mostrada = True
                time.sleep(1.0)
                continue
            alerta_camara_mostrada = False

        ret, frame = cap.read()
        if not ret:
            alerta_camara_mostrada = True
            time.sleep(0.2)
            continue
        alerta_camara_mostrada = False
        with frame_lock:
            ultimo_frame = frame
            t_ultimo_frame = time.time()
    if cap:
        cap.release()

# ==========================================
# BUCLE PRINCIPAL (VISIÓN YOLO + DECISIONES)
# ==========================================
def main():
    global estado_actual, running, tiempo_avance_inicio
    global alerta_servidor_mostrada
    global info_mochila, t_ultima_deteccion, t_ultimo_track, t_captura_analizada, resultado_frame, frames_cerca_camara, frames_det_circuito

    # 1. Autodiagnóstico modular de inicio
    autodiagnostico_hardware()

    # Si arrancamos en modo circuito, dejar la cámara mirando a la derecha desde el inicio
    if MODO_BUSQUEDA == 'circuito':
        apuntar_camara_derecha()

    # 2. Iniciar hilos independientes (Cámara, Sensores, Motores, Control 50 Hz, Voz, Teclado, Dashboard)
    threading.Thread(target=hilo_captura_camara, daemon=True).start()
    threading.Thread(target=hilo_lectura_sensores, daemon=True).start()
    threading.Thread(target=hilo_lectura_motores, daemon=True).start()
    threading.Thread(target=hilo_control_navegacion, daemon=True).start()
    threading.Thread(target=hilo_reconocimiento_voz, daemon=True).start()
    threading.Thread(target=hilo_teclado, daemon=True).start()
    threading.Thread(target=hilo_dashboard_terminal, daemon=True).start()

    # Conexión HTTP persistente: evita abrir un socket TCP nuevo en cada frame
    sesion_http = requests.Session()
    t_frame_procesado = 0.0
    fallos_seguidos = 0
    t_ultimo_reintento = 0.0

    try:
        while running:
            with frame_lock:
                frame = ultimo_frame
                t_captura = t_ultimo_frame
            if frame is None or t_captura <= t_frame_procesado:
                time.sleep(0.005)
                continue
            t_frame_procesado = t_captura

            # Servidor caído o no encontrado: volver a buscarlo cada 3 s (en todas las IPs candidatas)
            if not hw_servidor_ok:
                if time.time() - t_ultimo_reintento < 3.0:
                    time.sleep(0.05)
                    continue
                t_ultimo_reintento = time.time()
                actualizar_estado_servidor(*test_servidor_yolo())
                if not hw_servidor_ok:
                    continue

            ancho_real = frame.shape[1]
            centro_x_frame = ancho_real // 2

            # Enviar imagen reducida (YOLO usa imgsz=320): menos bytes por Wi-Fi = más FPS en el stream
            escala = ANCHO_ENVIO_YOLO / ancho_real
            if escala < 1.0:
                frame_envio = cv2.resize(frame, (ANCHO_ENVIO_YOLO, int(frame.shape[0] * escala)),
                                         interpolation=cv2.INTER_AREA)
            else:
                frame_envio = frame
                escala = 1.0
            _, encoded = cv2.imencode('.jpg', frame_envio, [cv2.IMWRITE_JPEG_QUALITY, CALIDAD_JPEG_ENVIO])

            try:
                res = sesion_http.post(
                    SERVER_URL,
                    files={'image': ('frame.jpg', encoded.tobytes(), 'image/jpeg')},
                    timeout=1.5
                )
                data = res.json()
                alerta_servidor_mostrada = False
                fallos_seguidos = 0
                t_captura_analizada = t_captura

                detecciones = data if isinstance(data, list) else data.get('detections', [])

                # Buscar la detección de mochila con mayor confianza
                mochila = None
                mejor_conf = -1.0
                for d in detecciones:
                    label = str(d.get('label', '')).lower()
                    conf_d = float(d.get('confidence', 0.0))
                    if any(c in label for c in CLASES_OBJETIVO) and conf_d > mejor_conf:
                        mochila = d
                        mejor_conf = conf_d

                if mochila is not None:
                    t_ultima_deteccion = time.time()
                    # Reescalar center_x a la resolución original (las ganancias están ajustadas a 640 px)
                    center_x = int(float(mochila.get('center_x', centro_x_frame * escala)) / escala)
                    conf = float(mochila.get('confidence', 0.0))
                    error_x  = center_x - centro_x_frame

                    # Calcular tamaño relativo del objeto en la imagen para saber si está cerca por cámara
                    alto_envio, ancho_envio = frame_envio.shape[:2]
                    altura_pct = float(mochila.get('altura_pct', 0.0))
                    area_pct   = float(mochila.get('area_pct', 0.0))
                    if altura_pct == 0.0 and 'height' in mochila and alto_envio > 0:
                        altura_pct = float(mochila['height']) / alto_envio
                    if area_pct == 0.0 and 'width' in mochila and 'height' in mochila and ancho_envio > 0 and alto_envio > 0:
                        area_pct = (float(mochila['width']) * float(mochila['height'])) / (ancho_envio * alto_envio)

                    cerca_camara = (altura_pct >= UMBRAL_ALTURA_CERCA) or (area_pct >= UMBRAL_AREA_CERCA)
                    if cerca_camara:
                        frames_cerca_camara += 1
                    else:
                        frames_cerca_camara = 0

                    info_mochila = {
                        'detectada': True,
                        'center_x': center_x,
                        'error_x': error_x,
                        'conf': conf,
                        'altura_pct': altura_pct,
                        'area_pct': area_pct,
                        'cerca_camara': cerca_camara,
                    }
                    resultado_frame = (t_captura, True, error_x)

                    # ¿Este frame se tomó con la cámara y el chasis quietos?
                    # Si no, su error_x ya no es válido y corregir con él produce sobregiro.
                    imagen_estable = t_captura >= t_imagen_estable

                    # 0A. En RECORRIDO_CIRCUITO: al detectar el objetivo con la cámara a la derecha,
                    #     parar, reproducir el audio y continuar el circuito hasta volver al inicio
                    if estado_actual == EstadoSistema.RECORRIDO_CIRCUITO:
                        if not objetivo_encontrado_en_vuelta:
                            frames_det_circuito += 1
                            if frames_det_circuito >= FRAMES_DETECCION_CIRCUITO:
                                activar_aviso_en_circuito()

                    # 0B. En AVISO_EN_CIRCUITO: esperar a que termine el audio
                    elif estado_actual == EstadoSistema.AVISO_EN_CIRCUITO:
                        pass

                    # 0. Si está avanzando hacia el objetivo y la cámara confirma cercanía -> llegada inmediata
                    elif (USAR_CAMARA_LLEGADA
                            and frames_cerca_camara >= FRAMES_CERCA_CAMARA
                            and estado_actual in (EstadoSistema.AVANZANDO_ULTRASONIDO,
                                                  EstadoSistema.AVANZANDO_A_MOCHILA,
                                                  EstadoSistema.ALINEANDO_MOCHILA)):
                        notificar_llegada_mochila(
                            f"Cámara (Alt={int(altura_pct*100)}%, Área={int(area_pct*100)}%)"
                        )

                    # 1. En REPOSO: solo la cámara sigue la mochila (desactivado en modo circuito para mantenerla a la derecha)
                    elif estado_actual == EstadoSistema.REPOSO:
                        if MODO_BUSQUEDA != 'circuito' and imagen_estable and abs(error_x) > 28 and (time.time() - t_ultimo_track >= 0.18):
                            t_ultimo_track = time.time()
                            steps_stepper = int(error_x * 0.07 * signo_tracking)
                            if steps_stepper == 0:
                                steps_stepper = 4 if (error_x * signo_tracking) > 0 else -4
                            steps_stepper = max(-25, min(25, steps_stepper))
                            mover_stepper(steps_stepper)

                    # 1A. En CENTRANDO: lo maneja el hilo de control (paso_centrado) con resultado_frame
                    elif estado_actual == EstadoSistema.CENTRANDO:
                        pass

                    # 1B. En ESCANEO: no mover nada, solo confirmar que la detección se sostiene
                    elif estado_actual == EstadoSistema.ESCANEO:
                        if imagen_estable:
                            confirmar_deteccion_escaneo()

                    # 2. En BÚSQUEDA (SEGUIR_PISTA / ALINEANDO_MOCHILA / AVANZANDO_A_MOCHILA)
                    elif estado_actual in [
                        EstadoSistema.SEGUIR_PISTA,
                        EstadoSistema.ALINEANDO_MOCHILA,
                        EstadoSistema.AVANZANDO_A_MOCHILA
                    ]:
                        steps_visual = 0
                        if abs(error_x) > 25:
                            steps_visual = int(error_x * 0.07 * signo_tracking)
                            if steps_visual == 0:
                                steps_visual = 4 if (error_x * signo_tracking) > 0 else -4
                            steps_visual = max(-25, min(25, steps_visual))

                        if not imagen_estable:
                            # Frame tomado en movimiento: no corregir; solo mantener el avance si ya íbamos.
                            if (estado_actual == EstadoSistema.AVANZANDO_A_MOCHILA
                                    and not (USAR_ULTRASONIDO_LLEGADA and 0 < distancia_frente <= DISTANCIA_OBJETIVO_CM)):
                                enviar_motor('w')

                        # Caso A: la cámara está girada respecto al chasis -> girar el chasis hacia ella
                        elif abs(pos_stepper_actual) > MARGEN_ALINEACION_PASOS:
                            estado_actual = EstadoSistema.ALINEANDO_MOCHILA
                            signo_pos = 1 if pos_stepper_actual > 0 else -1
                            dir_giro = 'd' if signo_pos > 0 else 'a'
                            # Pulso proporcional al ángulo: lejos = pulso largo, cerca = pulso corto
                            frac = min(1.0, abs(pos_stepper_actual) / LIMITE_BARRIDO_PASOS)
                            dur = DURACION_PULSO_MIN_S + (DURACION_PULSO_GIRO_S - DURACION_PULSO_MIN_S) * frac
                            if girar_chasis_pulso(dir_giro, dur):
                                # La cámara devuelve exactamente lo que giró el chasis (más el ajuste visual)
                                compensacion = -signo_pos * int(round(dur * PASOS_CAMARA_POR_SEG_GIRO))
                                pasos_combinados = max(-25, min(25, steps_visual + compensacion))
                                if abs(pasos_combinados) >= 3:
                                    mover_stepper(pasos_combinados)

                        # Caso B: cámara al frente pero mochila descentrada en la imagen.
                        #         Solo gira el chasis (antes giraban chasis Y cámara a la vez = doble corrección).
                        elif abs(error_x) > MARGEN_CENTRO_PX:
                            estado_actual = EstadoSistema.ALINEANDO_MOCHILA
                            frac = min(1.0, abs(error_x) / centro_x_frame)
                            dur = DURACION_PULSO_MIN_S + (DURACION_PULSO_GIRO_S - DURACION_PULSO_MIN_S) * frac
                            dir_giro = 'd' if (error_x * signo_tracking) > 0 else 'a'
                            girar_chasis_pulso(dir_giro, dur)

                        # Caso C: cámara al frente y mochila centrada -> avanzar
                        else:
                            if time.time() - t_ultimo_track >= 0.18 and abs(steps_visual) >= 4:
                                t_ultimo_track = time.time()
                                mover_stepper(steps_visual)

                            if estado_actual != EstadoSistema.AVANZANDO_A_MOCHILA:
                                estado_actual = EstadoSistema.AVANZANDO_A_MOCHILA
                                if tiempo_avance_inicio == 0.0:
                                    tiempo_avance_inicio = time.time()
                                log_evento("🎯 Mochila encarada: avanzando al objetivo")

                            if USAR_ULTRASONIDO_LLEGADA and (0 < distancia_frente <= DISTANCIA_OBJETIVO_CM):
                                notificar_llegada_mochila(f"Ultrasonido ({distancia_frente} cm <= {DISTANCIA_OBJETIVO_CM} cm)")
                            else:
                                enviar_motor('w')
                else:
                    frames_cerca_camara = 0
                    frames_det_circuito = 0
                    info_mochila = {'detectada': False, 'center_x': 0, 'error_x': 0, 'conf': 0.0, 'altura_pct': 0.0, 'area_pct': 0.0, 'cerca_camara': False}
                    resultado_frame = (t_captura, False, 0)

            except Exception as e:
                fallos_seguidos += 1
                if fallos_seguidos >= 3:
                    actualizar_estado_servidor(False, f"Perdido ({SERVER_URL}): {type(e).__name__}")
                    fallos_seguidos = 0
                if not alerta_servidor_mostrada:
                    alerta_servidor_mostrada = True
                time.sleep(0.2)

    except KeyboardInterrupt:
        print("\nCerrando sistema...")
    finally:
        running = False
        enviar_motor(' ', forzar=True)
        restaurar_terminal()
        if ser_sensores: ser_sensores.close()
        if ser_motores: ser_motores.close()
        print("\n>> Sistema detenido correctamente.")

if __name__ == '__main__':
    main()
