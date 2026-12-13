"""
interfaz.py - Dashboard ANSI en terminal SSH, lectura de teclado en vivo y reconocimiento de voz.
"""

import select
import sys
import termios
import time
import tty
import unicodedata

import speech_recognition as sr

import config
from estado import EstadoRobot, EstadoSistema
from hardware import ajustar_velocidad_pwm, enviar_motor, suprimir_salida_c
from navegacion import detener_robot, iniciar_circuito

_old_term_settings = None


# ==========================================
# GESTIÓN Y RESTAURACIÓN DE TERMINAL SSH
# ==========================================
def guardar_terminal():
    global _old_term_settings
    if sys.stdin.isatty():
        try:
            _old_term_settings = termios.tcgetattr(sys.stdin.fileno())
        except Exception:
            _old_term_settings = None


def restaurar_terminal():
    global _old_term_settings
    if _old_term_settings is not None:
        try:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, _old_term_settings)
        except Exception:
            pass
        _old_term_settings = None
    try:
        sys.stdout.write("\033[?25h\n")
        sys.stdout.flush()
    except Exception:
        pass


# ==========================================
# DASHBOARD EN TIEMPO REAL
# ==========================================
def _display_width(s: str) -> int:
    w = 0
    for c in s:
        if unicodedata.category(c) == 'Mn' or c == '\ufe0f':
            continue
        w += 2 if unicodedata.east_asian_width(c) in ('W', 'F') else 1
    return w


def _make_box_row(content: str, total_width: int = 76) -> str:
    prefix, suffix = "║ ", " ║"
    avail = total_width - _display_width(prefix) - _display_width(suffix)
    t, w_t = "", 0
    for c in content:
        if unicodedata.category(c) == 'Mn' or c == '\ufe0f':
            cw = 0
        else:
            cw = 2 if unicodedata.east_asian_width(c) in ('W', 'F') else 1
        if w_t + cw > avail:
            break
        t += c
        w_t += cw
    return f"{prefix}{t}{' ' * max(0, avail - w_t)}{suffix}"


def renderizar_dashboard(estado: EstadoRobot):
    if not sys.stdin.isatty():
        return

    sim_mic = "✅" if estado.hw_mic_ok else "❌"
    sim_par = "✅" if estado.hw_parlante_ok else "❌"
    sim_cam = "✅" if estado.hw_camara_ok else "❌"
    sim_sen = "✅" if estado.hw_sensores_ok else "❌"
    sim_mot = "✅" if estado.hw_motores_ok else "❌"
    sim_srv = "✅" if estado.hw_servidor_ok else "⚠️"

    # Sensor de línea 5 canales (HW-871)
    s = estado.sensores_linea
    s_syms = " ".join("■" if v else "□" for v in s)
    s_bits = "".join(str(v) for v in s)
    if estado.paquetes_sensores > 0 and (time.time() - estado.t_ultimo_tlm < 1.0):
        flujo_str = f"Activo ({estado.paquetes_sensores})"
    elif estado.paquetes_sensores > 0:
        flujo_str = "⚠️ Señal perdida"
    else:
        flujo_str = "❌ Sin datos (USB)"
    linea_str = f"HW-871 [{s_syms}] ({s_bits}) | {flujo_str}"

    # Cuadrante actual y total
    obj_cuad_str = f"Visto en C{estado.cuadrante_objetivo}" if estado.cuadrante_objetivo is not None else "Pendiente"
    cruce_tag = " [CRUCE]" if estado.en_cruce_cuadrante else ""
    if estado.editando_cuadrantes:
        cuadrante_str = f"Actual: {estado.cuadrante_actual} / Total: [{estado.buffer_cuadrantes}_] (Enter confirma, Esc cancela)"
    else:
        cuadrante_str = f"Actual: {estado.cuadrante_actual} / Total: {estado.total_cuadrantes}{cruce_tag} | Obj: {obj_cuad_str}"

    # Ultrasonido
    d = estado.distancia_frente
    if d <= config.DISTANCIA_OBJETIVO_CM:
        dist_str = f"🛑 {d} cm (Muy cerca)"
    elif d < 100:
        dist_str = f"⚠️ {d} cm (Cercano)"
    elif d < 400:
        dist_str = f"{d} cm"
    else:
        dist_str = "> 100 cm (Despejado)"

    # Motores chasis
    motor_desc = {
        'w': "AVANZAR (Adelante)",
        's': "RETROCEDER (Reversa)",
        'a': "GIRAR A LA IZQUIERDA",
        'd': "GIRAR A LA DERECHA",
        ' ': "DETENIDO / FRENO",
    }.get(estado.ultimo_comando_chasis, f"Comando '{estado.ultimo_comando_chasis}'")

    # Visión YOLO
    info = estado.info_mochila
    if info['detectada']:
        alt_p = int(round(info.get('altura_pct', 0.0) * 100))
        area_p = int(round(info.get('area_pct', 0.0) * 100))
        centrado_tag = " [CENTRADO]" if abs(info['error_x']) <= config.MARGEN_CENTRO_CIRCUITO_PX else ""
        vision_str = f"🎯 X={info['center_x']} Err={info['error_x']:+d}px | Alt={alt_p}% Área={area_p}%{centrado_tag}"
    elif estado.estado == EstadoSistema.RECORRIDO_CIRCUITO:
        vision_str = f"🔍 Recorriendo circuito (cámara fija der, C{estado.cuadrante_actual}/{estado.total_cuadrantes})"
    elif estado.estado == EstadoSistema.AVISO_EN_CIRCUITO:
        vision_str = f"🔔 Objetivo en C{estado.cuadrante_objetivo}: reproduciendo audio + espeak..."
    else:
        vision_str = "⏸️ Sistema en reposo (esperando orden)"

    top = "╔" + "═" * 74 + "╗"
    div = "╠" + "═" * 74 + "╣"
    bot = "╚" + "═" * 74 + "╝"

    rows = [
        top,
        _make_box_row("NAVBOT - PANEL DE MONITOREO EN TIEMPO REAL".center(72)),
        _make_box_row(f"ESTADO DEL ROBOT : [ {estado.estado.center(22)} ]"),
        div,
        _make_box_row("🛠️ DIAGNÓSTICO DE HARDWARE:"),
        _make_box_row(f"   [{sim_mic}] MICRÓFONO USB    : {estado.msg_mic}"),
        _make_box_row(f"   [{sim_par}] PARLANTE BT      : {estado.msg_parlante}"),
        _make_box_row(f"   [{sim_cam}] CÁMARA USB       : {estado.msg_camara}"),
        _make_box_row(f"   [{sim_sen}] ARDUINO SENSORES : {estado.msg_sensores}"),
        _make_box_row(f"   [{sim_mot}] ARDUINO MOTORES  : {estado.msg_motores}"),
        _make_box_row(f"   [{sim_srv}] SERVIDOR YOLO    : {estado.msg_servidor}"),
        div,
        _make_box_row(f"📡 SENSORES LÍNEA : {linea_str}"),
        _make_box_row(f"🧭 CUADRANTE      : {cuadrante_str}"),
        _make_box_row(f"📏 ULTRASONIDO    : {dist_str}"),
        _make_box_row(f"⚙️ MOTORES CHASIS : {motor_desc} | Vel PWM: {estado.velocidad_pwm_pct}%"),
        _make_box_row("🎥 CÁMARA         : FIJA mirando a la derecha (sin movimiento)"),
        _make_box_row(f"🎯 VISIÓN YOLO    : {vision_str}"),
        _make_box_row(f"🎤 VOZ ESCUCHADA  : {estado.ultima_voz_escuchada}"),
        div,
        _make_box_row(f"⌨️ ÚLTIMA ACCIÓN  : {estado.ultimo_evento_teclado}"),
        _make_box_row(f"📢 ESTADO / EVENTO: {estado.ultimo_evento_sistema}"),
        div,
        _make_box_row("⌨️ TECLAS DIRECTAS (Sin presionar Enter):"),
        _make_box_row("   [w/a/s/d] Mover Chasis | [+/-] Vel PWM | [ESPACIO] Frenar | [q] Salir"),
        _make_box_row("   [n] Cuadrantes (núm+Enter) | [b] Iniciar circuito"),
        bot,
    ]

    panel = "\033[H" + "\n".join(f"{r}\033[K" for r in rows) + "\n\033[K"
    sys.stdout.write(panel)
    sys.stdout.flush()


def hilo_dashboard_terminal(estado: EstadoRobot):
    time.sleep(2.5)
    if estado.running and sys.stdin.isatty():
        sys.stdout.write("\033[2J\033[H\033[?25l")
        sys.stdout.flush()
    while estado.running:
        try:
            renderizar_dashboard(estado)
            time.sleep(0.5)
        except Exception:
            pass


# ==========================================
# TECLADO EN VIVO (SSH)
# ==========================================
def _leer_tecla_no_bloqueante(timeout: float = 0.1):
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
            if rlist2 and sys.stdin.read(1) == '[':
                rlist3, _, _ = select.select([sys.stdin], [], [], 0.04)
                if rlist3:
                    return {'D': 'left', 'C': 'right', 'A': 'up', 'B': 'down'}.get(sys.stdin.read(1), 'esc')
            return 'esc'
        return ch
    except Exception:
        return None


def _manejar_edicion_cuadrantes(estado: EstadoRobot, tecla: str):
    if tecla in ('\r', '\n'):
        if estado.buffer_cuadrantes.isdigit() and int(estado.buffer_cuadrantes) >= 1:
            estado.total_cuadrantes = int(estado.buffer_cuadrantes)
            estado.ultimo_evento_teclado = f"Total cuadrantes: {estado.total_cuadrantes}"
            estado.log_evento(f"🧭 Total de cuadrantes ajustado a {estado.total_cuadrantes}")
        else:
            estado.ultimo_evento_teclado = "Cantidad de cuadrantes inválida (cancelado)"
        estado.editando_cuadrantes = False
        estado.buffer_cuadrantes = ""
    elif tecla == 'esc':
        estado.editando_cuadrantes = False
        estado.buffer_cuadrantes = ""
        estado.ultimo_evento_teclado = "Edición de cuadrantes cancelada"
    elif tecla in ('\x7f', '\b'):
        estado.buffer_cuadrantes = estado.buffer_cuadrantes[:-1]
        estado.ultimo_evento_teclado = f"Escriba cuadrantes: {estado.buffer_cuadrantes}_ (Enter confirma)"
    elif tecla.isdigit() and len(estado.buffer_cuadrantes) < 3:
        estado.buffer_cuadrantes += tecla
        estado.ultimo_evento_teclado = f"Escriba cuadrantes: {estado.buffer_cuadrantes}_ (Enter confirma)"
    renderizar_dashboard(estado)


def hilo_teclado(estado: EstadoRobot):
    if sys.stdin.isatty():
        try:
            tty.setcbreak(sys.stdin.fileno())
            attrs = termios.tcgetattr(sys.stdin.fileno())
            attrs[3] &= ~termios.ECHO
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, attrs)
        except Exception:
            pass

    while estado.running:
        try:
            if sys.stdin.isatty():
                tecla = _leer_tecla_no_bloqueante(timeout=0.1)
                if not tecla:
                    continue
                if estado.editando_cuadrantes:
                    _manejar_edicion_cuadrantes(estado, tecla)
                    continue
                cmd = tecla.lower()
            else:
                line = sys.stdin.readline()
                if not line:
                    time.sleep(0.2)
                    continue
                cmd = line.strip().lower()
                if estado.editando_cuadrantes:
                    estado.buffer_cuadrantes = cmd
                    _manejar_edicion_cuadrantes(estado, '\n')
                    continue

            if cmd == 'b':
                estado.ultimo_evento_teclado = "Circuito iniciado ('b')"
                iniciar_circuito(estado)
            elif cmd in (' ', 'stop'):
                estado.ultimo_evento_teclado = "Freno general (REPOSO)"
                detener_robot(estado, "Freno general (REPOSO)")
            elif cmd in ('w', 'up'):
                estado.estado = EstadoSistema.REPOSO
                estado.control_manual_activo = True
                enviar_motor(estado, 'w', forzar=True)
                estado.ultimo_evento_teclado = f"Avanzar manual (w, {estado.velocidad_pwm_pct}%)"
            elif cmd in ('s', 'down'):
                estado.estado = EstadoSistema.REPOSO
                estado.control_manual_activo = True
                enviar_motor(estado, 's', forzar=True)
                estado.ultimo_evento_teclado = f"Retroceder manual (s, {estado.velocidad_pwm_pct}%)"
            elif cmd == 'a':
                estado.estado = EstadoSistema.REPOSO
                estado.control_manual_activo = True
                enviar_motor(estado, 'a', forzar=True)
                estado.ultimo_evento_teclado = f"Giro izquierda manual (a, {estado.velocidad_pwm_pct}%)"
            elif cmd == 'd':
                estado.estado = EstadoSistema.REPOSO
                estado.control_manual_activo = True
                enviar_motor(estado, 'd', forzar=True)
                estado.ultimo_evento_teclado = f"Giro derecha manual (d, {estado.velocidad_pwm_pct}%)"
            elif cmd in ('+', '='):
                ajustar_velocidad_pwm(estado, estado.velocidad_pwm_pct + 10)
                estado.ultimo_evento_teclado = f"Subir velocidad PWM ({estado.velocidad_pwm_pct}%)"
            elif cmd == '-':
                ajustar_velocidad_pwm(estado, estado.velocidad_pwm_pct - 10)
                estado.ultimo_evento_teclado = f"Bajar velocidad PWM ({estado.velocidad_pwm_pct}%)"
            elif cmd == 'n':
                estado.editando_cuadrantes = True
                estado.buffer_cuadrantes = ""
                estado.ultimo_evento_teclado = "Escriba cantidad de cuadrantes + Enter (Esc cancela)"
            elif cmd == 'q':
                estado.ultimo_evento_teclado = "Saliendo..."
                estado.running = False
                break
            else:
                continue

            renderizar_dashboard(estado)
        except Exception:
            break


# ==========================================
# RECONOCIMIENTO DE VOZ (es-CL)
# ==========================================
def hilo_reconocimiento_voz(estado: EstadoRobot):
    if not estado.hw_mic_ok:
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

    while estado.running:
        try:
            with suprimir_salida_c():
                with mic as source:
                    audio = recognizer.listen(source, timeout=2.5, phrase_time_limit=3.5)
                texto = recognizer.recognize_google(audio, language="es-CL").lower()

            estado.ultima_voz_escuchada = f'"{texto}"'
            estado.log_evento(f'Voz: "{texto}"')
            renderizar_dashboard(estado)

            if estado.estado == EstadoSistema.REPOSO:
                if any(frase in texto for frase in config.TRIGGER_VOZ_BUSCAR):
                    iniciar_circuito(estado)
            elif estado.estado in (EstadoSistema.RECORRIDO_CIRCUITO, EstadoSistema.AVISO_EN_CIRCUITO):
                if any(frase in texto for frase in config.TRIGGER_VOZ_PARAR):
                    detener_robot(estado, "🛑 Parada por voz")
                    renderizar_dashboard(estado)
        except (sr.WaitTimeoutError, sr.UnknownValueError):
            pass
        except Exception:
            pass
