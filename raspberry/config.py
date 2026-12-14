"""
config.py - Parámetros y constantes ajustables del robot NAVBOT (modo circuito).
"""

# ==========================================
# SERVIDOR YOLO REMOTO
# ==========================================
CANDIDATOS_IP_YOLO = [
    '192.168.100.13',
    '192.168.100.89',
    '100.64.158.87',
    '10.122.232.242',
    '100.72.76.0',
]
SERVER_URL_DEFAULT = f'http://{CANDIDATOS_IP_YOLO[0]}:5000/detect'

# Etiquetas válidas devueltas por el servidor YOLO
# yolo11n_bastones_v2.pt -> 'white_cane' | yolo11n.pt (COCO) -> 'backpack'
CLASES_OBJETIVO = ['white_cane', 'mochila', 'backpack']

# ==========================================
# PUERTOS SERIALES (ARDUINOS)
# ==========================================
PUERTO_SENSORES = '/dev/ttyACM0'  # Arduino Sensores (HW-871 5CH + HC-SR04)
BAUD_SENSORES   = 115200

PUERTO_MOTORES  = '/dev/ttyUSB0'  # Arduino Motores (Tracción 4WD + PWM)
BAUD_MOTORES    = 9600

# ==========================================
# TRACCIÓN Y SENSOR DE LÍNEA (HW-871 5CH)
# ==========================================
# True si al enviar 'd' el robot gira a la IZQUIERDA (y 'a' a la derecha)
INVERTIR_GIRO_CHASIS    = True
# True si la barra HW-871 quedó montada al revés ([S1..S5] -> [S5..S1])
INVERTIR_SENSORES_LINEA = False
# Polaridad del HW-871: True porque entrega 1 fuera de la cinta (luz reflejada) y 0 sobre la cinta oscura
INVERTIR_LOGICA_LINEA   = True
PESOS_SENSORES_LINEA            = (-2, -1, 0, 1, 2)  # Pesos para [S1..S5] (<0 izq, 0 centro, >0 der)
TIEMPO_MAX_SIN_LINEA_S          = 2.0                # Si pierde la cinta más que esto, frena (REPOSO)
TIEMPO_GRACIA_RECTO_SIN_LINEA_S = 0.08               # Breve gracia recta (80 ms) ante reflejos/cortes antes de buscar girando
VELOCIDAD_PWM_INICIAL           = 50                 # Sincronizado con VELOCIDAD_NORMAL (60%) en Arduino Motores
DISTANCIA_OBJETIVO_CM   = 20                 # Umbral visual de alerta en el dashboard para ultrasonido

# ==========================================
# CÁMARA (FIJA MIRANDO A LA DERECHA)
# ==========================================
ANCHO_IMAGEN       = 640
ALTO_IMAGEN        = 480
ANCHO_ENVIO_YOLO   = 640  # 640 = resolución completa, 320 = más FPS
CALIDAD_JPEG_ENVIO = 85   # 70 = más liviano, 90 = más nítido

# ==========================================
# CIRCUITO POR CUADRANTES
# ==========================================
TOTAL_CUADRANTES           = 8     # Cantidad inicial de cuadrantes (editable en vivo con 'n' + número + Enter)
COOLDOWN_CUADRANTE_S       = 1.0   # Tiempo mínimo entre cruces para evitar doble conteo
LECTURAS_CRUCE_MIN         = 2     # Lecturas seguidas de cruce (a 100 Hz = 20 ms) para filtrar ruido puntual
VENTANA_CRUCE_S            = 0.18  # Ventana (180 ms) para aceptar que los 5 sensores pasen por el cruce aunque el robot entre chueco
CRUCE_SENSORES_SIMULTANEOS = 4     # Mínimo de sensores simultáneos (con extremos S1 y S5 activos) para validar cruce aunque falle 1 canal central
MARGEN_CENTRO_CIRCUITO_PX = 100   # Tolerancia horizontal (±px desde el centro de 640px) para detenerse
FRAMES_DETECCION_CIRCUITO = 2     # Frames seguidos viendo el objetivo centrado para activar el aviso
ANUNCIAR_CUADRANTE_VOZ    = True  # True: tras el sonido de alerta anuncia el cuadrante con espeak
PITIDO_CUADRANTE          = True  # True: reproduce un pitido corto cada vez que cruza a un nuevo cuadrante
PAUSA_TRAS_AUDIO_S        = 0.5   # Pausa breve tras el audio antes de reanudar la marcha

# ==========================================
# COMANDOS DE VOZ (es-CL)
# ==========================================
TRIGGER_VOZ_BUSCAR = [
    "donde esta el bastón",
    "dónde está el bastón",
    "busca el bastón",
    "buscar bastón",
    "donde esta mi bastón",
    "dónde está mi bastón",
    "encuentra el bastón",
    "iniciar busqueda",
    "busca",
]

TRIGGER_VOZ_PARAR = [
    "stop",
    "alto",
    "frena",
    "para",
    "detente",
    "detener",
    "cancela",
    "cancelar",
    "listo",
]
