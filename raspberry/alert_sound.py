"""
alert_sound.py - Gestión de reproducción de audios desde la carpeta 'Audios'
en la raíz del proyecto para la Raspberry Pi, con reconexión Bluetooth.
"""
import math
import os
import struct
import subprocess
import sys
import tempfile
import threading
import wave

# Dirección MAC del parlante Bluetooth vinculado
MAC_PARLANTE = "41:42:34:98:75:BE"

# Si es True, evita hacer print() directos para no desarmar el dashboard ANSI de controlador_central.py
MODO_DASHBOARD = False

# Lock para evitar que dos reproducciones simultáneas (ej. pitido + alerta) se pisen en el parlante BT
_audio_lock = threading.Lock()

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
    """Reproduce un archivo de audio con mpv, paplay o aplay sin ensuciar la terminal."""
    comandos = [["mpv", "--no-video", "--really-quiet", ruta_archivo]]
    if ruta_archivo.lower().endswith(".wav"):
        comandos.append(["paplay", ruta_archivo])
        comandos.append(["aplay", "-q", ruta_archivo])

    for cmd in comandos:
        try:
            res = subprocess.run(
                cmd,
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
    with _audio_lock:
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
    """Reproduce el audio 'conectado.mp3' de la carpeta Audios al pedir buscar el bastón."""
    _log_audio("\n🔊 [ALTAVOZ] Reproduciendo sonido de conexión (conectado.mp3)...")
    reproducir_audio("conectado.mp3", fallback_texto="Iniciando búsqueda")

def sonar_alerta():
    """
    Reproduce el sonido de llegada al objetivo desde la carpeta Audios.
    Permite reproducir alerta.mp3, mochila.mp3, o cualquier otro audio disponible.
    """
    with _audio_lock:
        _log_audio("\n🔔 [ALTAVOZ] ¡OBJETIVO ALCANZADO!")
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
                            if fl.endswith(('.mp3', '.wav', '.opus', '.ogg', '.m4a')) and "conectado" not in fl and "prueba_voz" not in fl and "pitido" not in fl and "beep" not in fl and "cuadrante_" not in fl:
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
        _emitir_fallback("Bastón encontrado")


def _obtener_wav_pitido(frecuencia_hz=1000, duracion_s=0.22, sample_rate=44100):
    """
    Genera (una sola vez) un archivo WAV estéreo a 44.1 kHz (formato nativo Bluetooth A2DP)
    con 250 ms de silencio inicial para despertar el parlante BT sin cortar el inicio del pitido.
    """
    ruta_wav = os.path.join(tempfile.gettempdir(), "navbot_pitido_cuadrante_v2.wav")
    if os.path.isfile(ruta_wav):
        return ruta_wav

    silencio_ini = int(sample_rate * 0.25)  # 250 ms para despertar el enlace Bluetooth A2DP
    silencio_fin = int(sample_rate * 0.12)  # 120 ms cola limpia
    n_muestras = int(sample_rate * duracion_s)
    fade = max(1, int(sample_rate * 0.015))  # 15 ms fade-in / fade-out
    amplitud = 26000

    frames = bytearray(silencio_ini * 4)  # 4 bytes por frame estéreo int16 (L+R)
    for i in range(n_muestras):
        env = 1.0
        if i < fade:
            env = i / fade
        elif i >= n_muestras - fade:
            env = (n_muestras - 1 - i) / fade
        muestra = int(amplitud * env * math.sin(2.0 * math.pi * frecuencia_hz * i / sample_rate))
        frames.extend(struct.pack("<hh", muestra, muestra))
    frames.extend(bytes(silencio_fin * 4))

    with wave.open(ruta_wav, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(frames))

    return ruta_wav


def _agregar_silencio_bt_wav(ruta_entrada, ruta_salida, silencio_ini_s=0.25, silencio_fin_s=0.15):
    """Agrega un breve silencio inicial/final a un WAV para evitar que Bluetooth corte la primera sílaba."""
    try:
        with wave.open(ruta_entrada, "rb") as w_in:
            params = w_in.getparams()
            datos = w_in.readframes(w_in.getnframes())
        bytes_por_frame = params.nchannels * params.sampwidth
        pad_ini = bytes(int(params.framerate * silencio_ini_s) * bytes_por_frame)
        pad_fin = bytes(int(params.framerate * silencio_fin_s) * bytes_por_frame)
        with wave.open(ruta_salida, "wb") as w_out:
            w_out.setparams(params)
            w_out.writeframes(pad_ini + datos + pad_fin)
        return ruta_salida
    except Exception:
        return ruta_entrada


def sonar_pitido_cuadrante():
    """
    Emite un pitido corto al cruzar un cuadrante.
    Si ya hay un audio prioritario reproduciéndose (alerta o voz), se omite para no pisarlo.
    """
    if not _audio_lock.acquire(blocking=False):
        return False
    try:
        for nombre in ("pitido.mp3", "pitido.wav", "beep.mp3", "beep.wav"):
            ruta = buscar_archivo_audio(nombre)
            if ruta and _ejecutar_reproductor(ruta):
                return True

        ruta_wav = _obtener_wav_pitido()
        return _ejecutar_reproductor(ruta_wav)
    except Exception:
        return False
    finally:
        _audio_lock.release()


def anunciar_cuadrante(numero_cuadrante):
    """
    Anuncia por parlante Bluetooth el cuadrante donde se detectó el bastón.
    Genera un WAV con espeak-ng / espeak / pico2wave y lo reproduce con mpv para asegurar
    que salga por el parlante Bluetooth (en vez del jack/HDMI por defecto de ALSA).
    """
    with _audio_lock:
        asegurar_conexion_bluetooth()

        # 1. Si existe un audio pregrabado en Audios/ (ej. cuadrante_1.mp3), usarlo primero
        for nombre in (f"cuadrante_{numero_cuadrante}.mp3", f"cuadrante_{numero_cuadrante}.wav"):
            ruta = buscar_archivo_audio(nombre)
            if ruta and _ejecutar_reproductor(ruta):
                return True

        # 2. Sintetizar voz offline a WAV y reproducir vía mpv (ruteo confiable a Bluetooth)
        texto = f"Bastón encontrado en el cuadrante {numero_cuadrante}"
        wav_raw = os.path.join(tempfile.gettempdir(), f"navbot_cuad_{numero_cuadrante}_raw.wav")
        wav_bt  = os.path.join(tempfile.gettempdir(), f"navbot_cuad_{numero_cuadrante}_bt.wav")

        generadores = [
            ["espeak-ng", "-v", "es-la", "-s", "145", "-w", wav_raw, texto],
            ["espeak-ng", "-v", "es", "-s", "145", "-w", wav_raw, texto],
            ["espeak", "-v", "es-la", "-s", "145", "-w", wav_raw, texto],
            ["espeak", "-v", "es", "-s", "145", "-w", wav_raw, texto],
            ["pico2wave", "-l", "es-ES", "-w", wav_raw, texto],
        ]
        for cmd in generadores:
            try:
                res = subprocess.run(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=8
                )
                if res.returncode == 0 and os.path.isfile(wav_raw) and os.path.getsize(wav_raw) > 44:
                    ruta_final = _agregar_silencio_bt_wav(wav_raw, wav_bt)
                    if _ejecutar_reproductor(ruta_final):
                        return True
            except Exception:
                pass

        # 3. Último respaldo directo por si -w falló pero el binario puede hablar directo
        for cmd_directo in (["espeak-ng", "-v", "es", texto], ["espeak", "-v", "es", texto]):
            try:
                res = subprocess.run(
                    cmd_directo,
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
