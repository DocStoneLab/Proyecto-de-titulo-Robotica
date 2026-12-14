"""
alert_sound.py - Gestión de reproducción de audios desde la carpeta 'Audios'
en la raíz del proyecto para la Raspberry Pi, con reconexión Bluetooth.
"""
import os
import sys
import subprocess

# Dirección MAC del parlante Bluetooth vinculado
MAC_PARLANTE = "41:42:34:98:75:BE"

# Si es True, evita hacer print() directos para no desarmar el dashboard ANSI de controlador_central.py
MODO_DASHBOARD = False

def _log_audio(msg):
    if not MODO_DASHBOARD:
        print(msg)

def obtener_carpetas_audios():
    """
    Retorna una lista de rutas candidatas donde buscar archivos de audio,
    priorizando la carpeta 'Audios' del repositorio actual y rutas en la Raspberry Pi.
    """
    dir_actual = os.path.dirname(os.path.abspath(__file__))
    raiz_proyecto = os.path.abspath(os.path.join(dir_actual, ".."))
    candidatas = [
        os.path.join(raiz_proyecto, "Audios"),
        os.path.join(dir_actual, "Audios"),
        os.path.expanduser("~/Projects/Proyecto-de-titulo-Robotica/Audios"),
        os.path.expanduser("~/sketches/Proyecto-de-titulo-Robotica/Audios"),
        dir_actual,  # Incluye raspberry/ (donde está prueba_voz.wav)
    ]
    existentes = [c for c in candidatas if os.path.isdir(c)]
    return existentes if existentes else [candidatas[0]]

def obtener_carpeta_audios():
    """Retorna la carpeta principal de audios detectada."""
    return obtener_carpetas_audios()[0]

def asegurar_conexion_bluetooth():
    """Verifica si el parlante está conectado y, si no lo está, lo conecta automáticamente."""
    try:
        check = subprocess.run(
            ["bluetoothctl", "info", MAC_PARLANTE],
            capture_output=True,
            text=True,
            timeout=2
        )
        if "Connected: yes" not in check.stdout:
            _log_audio(f">> [BLUETOOTH] Reconectando parlante {MAC_PARLANTE}...")
            subprocess.run(
                ["bluetoothctl", "connect", MAC_PARLANTE],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5
            )
    except Exception:
        pass

def buscar_archivo_audio(nombre_archivo):
    """
    Busca un archivo de audio dentro de las carpetas candidatas de 'Audios'.
    Soporta búsqueda exacta o sin distinción de mayúsculas/minúsculas.
    """
    nombre_lower = nombre_archivo.lower()
    for carpeta in obtener_carpetas_audios():
        if not os.path.isdir(carpeta):
            continue

        # 1. Coincidencia directa
        ruta_directa = os.path.join(carpeta, nombre_archivo)
        if os.path.isfile(ruta_directa):
            return ruta_directa

        # 2. Búsqueda insensible a mayúsculas/minúsculas y sin extensión
        try:
            for f in os.listdir(carpeta):
                if f.lower() == nombre_lower or os.path.splitext(f.lower())[0] == nombre_lower:
                    ruta_cand = os.path.join(carpeta, f)
                    if os.path.isfile(ruta_cand):
                        return ruta_cand
        except Exception:
            pass

    return None

def _ejecutar_reproductor(ruta_archivo):
    """Reproduce un archivo de audio con mpv o aplay sin ensuciar la terminal."""
    try:
        res = subprocess.run(
            ["mpv", "--no-video", ruta_archivo],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15
        )
        if res.returncode == 0:
            return True
    except Exception:
        pass

    if ruta_archivo.lower().endswith(".wav"):
        try:
            res = subprocess.run(
                ["aplay", "-q", ruta_archivo],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15
            )
            if res.returncode == 0:
                return True
        except Exception:
            pass
    return False

def _emitir_fallback(fallback_texto):
    """Emite sonido alternativo con aplay o espeak sin bloquear ni ensuciar stdout."""
    try:
        if os.path.isfile("/usr/share/sounds/alsa/Front_Center.wav"):
            res = subprocess.run(
                ["aplay", "-q", "/usr/share/sounds/alsa/Front_Center.wav"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5
            )
            if res.returncode == 0:
                return
    except Exception:
        pass

    if fallback_texto:
        try:
            subprocess.run(
                ["espeak", "-v", "es", fallback_texto],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5
            )
        except Exception:
            pass

def reproducir_audio(nombre_archivo, fallback_texto=None):
    """
    Reproduce un archivo de audio ubicado en la carpeta 'Audios' mediante mpv/aplay.
    Si no se encuentra o falla, emite un aviso sonoro alternativo.
    """
    asegurar_conexion_bluetooth()

    archivo = buscar_archivo_audio(nombre_archivo)
    if archivo and os.path.isfile(archivo):
        _log_audio(f"🔊 [AUDIO] Reproduciendo: {archivo}")
        if _ejecutar_reproductor(archivo):
            return True

    _log_audio(f"⚠️ [AUDIO] No se encontró '{nombre_archivo}' en '{obtener_carpeta_audios()}'.")
    _emitir_fallback(fallback_texto)
    return False

def sonar_conexion():
    """Reproduce el audio 'conectado.mp3' de la carpeta Audios al pedir buscar la mochila."""
    _log_audio("\n🔊 [ALTAVOZ] Reproduciendo sonido de conexión (conectado.mp3)...")
    reproducir_audio("conectado.mp3", fallback_texto="Iniciando búsqueda")

def sonar_alerta():
    """
    Reproduce el sonido de llegada al objetivo desde la carpeta Audios.
    Permite reproducir alerta.mp3, mochila.mp3, o cualquier otro audio disponible.
    """
    _log_audio("\n🔔 [ALTAVOZ] ¡MOCHILA ALCANZADA!")
    asegurar_conexion_bluetooth()

    # Prioridades de nombres para la alerta de llegada
    posibles_nombres = ["alerta.mp3", "mochila.mp3", "llegada.mp3", "objetivo.mp3"]
    archivo_encontrado = None

    for nombre in posibles_nombres:
        ruta = buscar_archivo_audio(nombre)
        if ruta:
            archivo_encontrado = ruta
            break

    # Si no tiene esos nombres, busca cualquier otro audio en las carpetas Audios/ que no sea conectado.mp3 ni prueba_voz.wav
    if not archivo_encontrado:
        for carpeta in obtener_carpetas_audios():
            if os.path.isdir(carpeta):
                try:
                    for f in sorted(os.listdir(carpeta)):
                        fl = f.lower()
                        if fl.endswith(('.mp3', '.wav', '.opus', '.ogg', '.m4a')) and "conectado" not in fl and "prueba_voz" not in fl:
                            archivo_encontrado = os.path.join(carpeta, f)
                            break
                except Exception:
                    pass
            if archivo_encontrado:
                break

    if archivo_encontrado:
        _log_audio(f"🔊 [AUDIO] Reproduciendo audio de llegada: {archivo_encontrado}")
        if _ejecutar_reproductor(archivo_encontrado):
            return

    # Fallback si aún no hay un segundo audio en Audios
    _log_audio(">> [AUDIO] No se encontró audio de llegada en 'Audios/'. Emitiendo señal acústica...")
    _emitir_fallback("Mochila alcanzada")


def anunciar_cuadrante(numero_cuadrante):
    """
    Anuncia por parlante el cuadrante donde se detectó el objetivo usando espeak (TTS offline).
    Funciona dinámicamente para cualquier número de cuadrantes.
    """
    asegurar_conexion_bluetooth()
    texto = f"Objetivo en el cuadrante {numero_cuadrante}"
    for cmd_tts in (["espeak", "-v", "es", texto], ["espeak-ng", "-v", "es", texto]):
        try:
            res = subprocess.run(
                cmd_tts,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=8
            )
            if res.returncode == 0:
                return True
        except Exception:
            pass
    return False

if __name__ == "__main__":
    print(f"Carpetas de audios detectadas: {obtener_carpetas_audios()}")
    print("Probando sonido de conexión (conectado.mp3)...")
    sonar_conexion()
