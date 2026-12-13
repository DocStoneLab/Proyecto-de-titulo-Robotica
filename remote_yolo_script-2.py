from flask import Flask, request, jsonify, Response
from ultralytics import YOLO
import numpy as np
import cv2
import threading
import time

app = Flask(__name__)
model = YOLO('yolo11n_bastones_v2.pt')
IMGSZ_YOLO = 320  # Tamaño de inferencia; 480 o 640 detecta mejor objetos lejanos (más lento)

# Shared frame buffer
latest_frame = None
frame_id = 0
frame_cond = threading.Condition()  # avisa al stream cuando llega un frame nuevo

def draw_detections(img, results):
    for box in results[0].boxes:
        cls = int(box.cls[0])
        conf = float(box.conf[0])
        x1, y1, x2, y2 = map(int, box.xyxy[0].tolist())
        label = f"{model.names[cls]} {conf:.2f}"
        cv2.rectangle(img, (x1, y1), (x2, y2), (0, 255, 0), 2)
        cv2.putText(img, label, (x1, y1 - 10),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 2)
    return img

@app.route('/detect', methods=['POST'])
def detect():
    global latest_frame, frame_id

    file = request.files['image']
    img = cv2.imdecode(np.frombuffer(file.read(), np.uint8), cv2.IMREAD_COLOR)
    results = model(img, imgsz=IMGSZ_YOLO, conf=0.6, verbose=False)

    # Upscale for display
    if img.shape[1] == 640 and img.shape[0] == 480:
        display_img = img.copy()  # Ya viene a resolución completa: no reescalar (evita imagen borrosa)
    else:
        display_img = cv2.resize(img, (640, 480), interpolation=cv2.INTER_LINEAR)
    
    # Scale bounding boxes to match upscaled size
    scale_x = 640 / img.shape[1]
    scale_y = 480 / img.shape[0]

    for box in results[0].boxes:
        cls = int(box.cls[0])
        conf = float(box.conf[0])
        x1, y1, x2, y2 = box.xyxy[0].tolist()

        # Scale coordinates
        x1, x2 = int(x1 * scale_x), int(x2 * scale_x)
        y1, y2 = int(y1 * scale_y), int(y2 * scale_y)

        label = f"{model.names[cls]} {conf:.2f}"
        cv2.rectangle(display_img, (x1, y1), (x2, y2), (0, 255, 0), 2)
        cv2.putText(display_img, label, (x1, y1 - 10),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.6, (0, 255, 0), 2)

    _, buffer = cv2.imencode('.jpg', display_img, [cv2.IMWRITE_JPEG_QUALITY, 90])
    with frame_cond:
        latest_frame = buffer.tobytes()
        frame_id += 1
        frame_cond.notify_all()

    # Build detections response
    detections = []
    for box in results[0].boxes:
        cls = int(box.cls[0])
        conf = float(box.conf[0])
        x1, y1, x2, y2 = box.xyxy[0].tolist()
        center_x = int((x1 + x2) / 2)
        detections.append({
            'label': model.names[cls],
            'confidence': conf,
            'center_x': center_x
        })
    return jsonify(detections)

def generate_stream():
    ultimo_id = -1
    while True:
        # Esperar a que llegue un frame nuevo en vez de reenviar el mismo cada 50 ms
        with frame_cond:
            frame_cond.wait_for(lambda: frame_id != ultimo_id, timeout=1.0)
            frame = latest_frame
            ultimo_id = frame_id
        if frame:
            yield (b'--frame\r\n'
                   b'Content-Type: image/jpeg\r\n\r\n' + frame + b'\r\n')
        else:
            # Send a blank frame while waiting for first frame
            blank = np.zeros((480, 640, 3), dtype=np.uint8)
            cv2.putText(blank, 'Waiting for frames...', (100, 240),
                        cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 0), 2)
            _, buffer = cv2.imencode('.jpg', blank)
            yield (b'--frame\r\n'
                   b'Content-Type: image/jpeg\r\n\r\n' + buffer.tobytes() + b'\r\n')

@app.route('/stream')
def stream():
    return Response(generate_stream(),
                    mimetype='multipart/x-mixed-replace; boundary=frame')

@app.route('/status')
def status():
    with frame_cond:
        has_frame = latest_frame is not None
    return jsonify({
        'has_frame': has_frame,
        'model_loaded': model is not None
    })

@app.route('/')
def index():
    return '''
        <html>
        <head>
            <title>YOLO Live Detection</title>
            <style>
                body { background: #111; display: flex; justify-content: center;
                       align-items: center; height: 100vh; margin: 0; }
                img  { border: 2px solid #0f0; max-width: 100%; }
            </style>
        </head>
        <body>
            <img src="/stream">
        </body>
        </html>
    '''

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, threaded=True)