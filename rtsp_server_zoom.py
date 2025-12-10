#!/usr/bin/env python3
import os
import cv2
import numpy as np
import gi
from datetime import datetime

gi.require_version("Gst", "1.0")
gi.require_version("GstRtspServer", "1.0")
gi.require_version("GstApp", "1.0")

from gi.repository import Gst, GstRtspServer, GstApp

Gst.init(None)

# Shared socket for the RTSP server source
SHM_SOCKET_PATH = "/tmp/camera_h264.sock"

# Capture resolution (pick the highest mode that is reliable on your sensor/driver)
BASE_WIDTH = 2048
BASE_HEIGHT = 2048

# Output/preview resolution (letterboxed to keep aspect)
OUTPUT_WIDTH = 1920
# Match height to display; adjust if you want a different preview size.
OUTPUT_HEIGHT = 1080

# Zoom / control settings
MIN_ZOOM = 1.0
MAX_ZOOM = 8.0
ZOOM_STEP = 0.2
APPLY_CROSS_IMMEDIATELY = False  # when False, moving the cross while zoomed waits until next zoom change
CROSS_STEP = 0.01                # arrow-key step for crosshair (normalized frame coordinates)

# Window name for OpenCV preview
WINDOW_NAME = "RTSP Preview (OpenCV)"


class CameraFactory(GstRtspServer.RTSPMediaFactory):
    """
    RTSP factory that reads encoded H.264 from shared memory and wraps it into RTP/H.264.
    """
    def __init__(self):
        super().__init__()
        self.set_shared(True)

    def do_create_element(self, url):
        pipeline_str = (
            f"shmsrc is-live=true do-timestamp=true socket-path={SHM_SOCKET_PATH} ! "
            "video/x-h264,stream-format=byte-stream ! "
            "h264parse config-interval=1 ! "
            "rtph264pay pt=96 config-interval=1 name=pay0 "
        )
        print("RTSP pipeline:\n", pipeline_str)
        return Gst.parse_launch(pipeline_str)


def clamp(val, min_val, max_val):
    return max(min_val, min(max_val, val))


def update_crop(crop_element, zoom_state):
    """
    Update videocrop based on zoom level and center.
    """
    if crop_element is None:
        return

    w = BASE_WIDTH
    h = BASE_HEIGHT
    z = clamp(zoom_state["level"], MIN_ZOOM, MAX_ZOOM)

    crop_w = int(w / z)
    crop_h = int(h / z)
    crop_w = max(1, min(w, crop_w))
    crop_h = max(1, min(h, crop_h))

    cx = clamp(zoom_state["center"][0], 0.0, 1.0) * w
    cy = clamp(zoom_state["center"][1], 0.0, 1.0) * h

    left = int(round(cx - crop_w / 2))
    top = int(round(cy - crop_h / 2))
    left = clamp(left, 0, w - crop_w)
    top = clamp(top, 0, h - crop_h)

    right = w - crop_w - left
    bottom = h - crop_h - top

    crop_element.set_property("left", left)
    crop_element.set_property("right", right)
    crop_element.set_property("top", top)
    crop_element.set_property("bottom", bottom)

    zoom_state["last_crop"] = {
        "left": left,
        "top": top,
        "width": crop_w,
        "height": crop_h,
    }


def update_zoom_overlays(overlays, zoom_level):
    for overlay in overlays:
        if overlay is not None:
            overlay.set_property("text", f"{zoom_level:.1f}x")


def apply_focus_and_zoom(crop_element, zoom_state, zoom_overlays):
    update_crop(crop_element, zoom_state)
    update_zoom_overlays(zoom_overlays, zoom_state["level"])


def handle_key(key, zoom_state, crop_element, zoom_overlays):
    """
    Handle keyboard input from OpenCV window.
    """
    # Zoom in (= / +)
    if key in (ord("="), ord("+")):
        zoom_state["level"] = min(MAX_ZOOM, zoom_state["level"] + ZOOM_STEP)
        apply_focus_and_zoom(crop_element, zoom_state, zoom_overlays)
        return True

    # Zoom out (-)
    if key == ord("-"):
        zoom_state["level"] = max(MIN_ZOOM, zoom_state["level"] - ZOOM_STEP)
        apply_focus_and_zoom(crop_element, zoom_state, zoom_overlays)
        return True

    # Arrow keys (OpenCV codes)
    dx = dy = 0.0
    if key == 81:  # left
        dx = -CROSS_STEP
    elif key == 83:  # right
        dx = CROSS_STEP
    elif key == 82:  # up
        dy = -CROSS_STEP
    elif key == 84:  # down
        dy = CROSS_STEP

    if dx != 0.0 or dy != 0.0:
        zoom_state["center"] = (
            clamp(zoom_state["center"][0] + dx, 0.0, 1.0),
            clamp(zoom_state["center"][1] + dy, 0.0, 1.0),
        )
        if APPLY_CROSS_IMMEDIATELY or zoom_state["level"] <= 1.0:
            apply_focus_and_zoom(crop_element, zoom_state, zoom_overlays)
        return True

    return False


def draw_overlay(frame, zoom_state):
    """
    Draw crosshair and zoom text on the OpenCV frame.
    """
    h, w, _ = frame.shape
    focus_x = zoom_state["center"][0] * BASE_WIDTH
    focus_y = zoom_state["center"][1] * BASE_HEIGHT

    crop_info = zoom_state.get("last_crop")
    if crop_info:
        rel_x = (focus_x - crop_info["left"]) / max(1, crop_info["width"])
        rel_y = (focus_y - crop_info["top"]) / max(1, crop_info["height"])
    else:
        rel_x = zoom_state["center"][0]
        rel_y = zoom_state["center"][1]

    cx = int(clamp(rel_x, 0.0, 1.0) * w)
    cy = int(clamp(rel_y, 0.0, 1.0) * h)

    cross_size = max(10, int(min(w, h) * 0.03))
    color = (0, 0, 255)  # BGR red
    thickness = 2
    cv2.line(frame, (cx - cross_size, cy), (cx + cross_size, cy), color, thickness)
    cv2.line(frame, (cx, cy - cross_size), (cx, cy + cross_size), color, thickness)
    cv2.circle(frame, (cx, cy), cross_size // 2, color, thickness)

    # Zoom text
    cv2.putText(
        frame,
        f"{zoom_state['level']:.1f}x",
        (10, 30),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.0,
        (255, 255, 255),
        2,
        cv2.LINE_AA,
    )


def start_recording(frame_info, recorder):
    size = (frame_info.get("width", OUTPUT_WIDTH), frame_info.get("height", OUTPUT_HEIGHT))
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    path = f"recording_{datetime.now().strftime('%Y%m%d_%H%M%S')}.mp4"
    writer = cv2.VideoWriter(path, fourcc, 30.0, size)
    if not writer.isOpened():
        print("Failed to start recording")
        return
    recorder["writer"] = writer
    recorder["size"] = size
    print(f"Recording started: {path}")


def stop_recording(recorder):
    writer = recorder.get("writer")
    if writer is not None:
        writer.release()
    recorder["writer"] = None
    recorder["size"] = None
    print("Recording stopped")


def create_producer_pipeline():
    """
    Creates the producer pipeline:
      libcamerasrc -> videoconvert -> videocrop -> tee
        tee. -> queue -> videoscale (letterbox) -> BGR -> appsink (OpenCV preview)
        tee. -> queue -> videoscale (letterbox) -> textoverlay -> timeoverlay -> encoder -> shmsink (RTSP)
    """
    # Clean old socket if exists
    try:
        if os.path.exists(SHM_SOCKET_PATH):
            os.unlink(SHM_SOCKET_PATH)
    except OSError:
        pass

    pipeline_str = (
        "libcamerasrc ! "
        f"video/x-raw,width={BASE_WIDTH},height={BASE_HEIGHT},framerate=30/1,format=NV12 ! "
        "videoconvert ! "
        "videocrop name=crop ! "
        "tee name=t "

        # Preview branch
        "t. ! queue leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0 ! "
        "videoscale add-borders=true ! "
        f"video/x-raw,width={OUTPUT_WIDTH},height={OUTPUT_HEIGHT},pixel-aspect-ratio=1/1,format=BGR ! "
        "appsink name=appsink emit-signals=true max-buffers=2 drop=true sync=false "

        # Encoded branch
        "t. ! queue leaky=downstream max-size-buffers=2 max-size-bytes=0 max-size-time=0 ! "
        "videoscale add-borders=true ! "
        f"video/x-raw,width={OUTPUT_WIDTH},height={OUTPUT_HEIGHT},pixel-aspect-ratio=1/1 ! "
        "videoconvert ! "
        "textoverlay name=zoomoverlay_stream text='1.0x' valignment=top halignment=left shaded-background=true font-desc='Sans Bold 18' ! "
        "timeoverlay shaded-background=true ! "
        "openh264enc bitrate=4000000 gop-size=30 complexity=low rate-control=1 ! "
        "video/x-h264,profile=high,stream-format=byte-stream ! "
        "h264parse config-interval=1 ! "
        f"shmsink socket-path={SHM_SOCKET_PATH} sync=false wait-for-connection=false shm-size=2097152 "
    )

    print("Producer pipeline:\n", pipeline_str)
    pipeline = Gst.parse_launch(pipeline_str)

    crop = pipeline.get_by_name("crop")
    appsink = pipeline.get_by_name("appsink")
    overlay_stream = pipeline.get_by_name("zoomoverlay_stream")

    if appsink:
        appsink.set_property("emit-signals", True)

    return pipeline, crop, [overlay_stream], appsink


def main():
    # Build pipeline
    producer, crop_element, zoom_overlays, appsink = create_producer_pipeline()

    # Zoom state
    zoom_state = {"level": 1.0, "center": (0.5, 0.5)}
    update_crop(crop_element, zoom_state)
    update_zoom_overlays(zoom_overlays, zoom_state["level"])

    # Recording state
    recorder = {"writer": None, "size": None}

    # Start RTSP server
    server = GstRtspServer.RTSPServer()
    server.set_service("8554")
    mounts = server.get_mount_points()
    factory = CameraFactory()
    mounts.add_factory("/stream", factory)
    server.attach(None)

    # Start pipeline
    ret = producer.set_state(Gst.State.PLAYING)
    if ret == Gst.StateChangeReturn.FAILURE:
        print("Failed to start producer pipeline")
        return

    bus = producer.get_bus()
    bus.add_signal_watch()

    def on_bus_message(bus, msg):
        if msg.type == Gst.MessageType.ERROR:
            err, debug = msg.parse_error()
            print("GStreamer ERROR:", err, debug)
        elif msg.type == Gst.MessageType.WARNING:
            err, debug = msg.parse_warning()
            print("GStreamer WARNING:", err, debug)
        return True

    bus.connect("message", on_bus_message)

    # OpenCV window and mouse callback
    # Fullscreen OpenCV preview (no GUI buttons)
    cv2.namedWindow(WINDOW_NAME, cv2.WINDOW_NORMAL)
    cv2.setWindowProperty(WINDOW_NAME, cv2.WND_PROP_FULLSCREEN, cv2.WINDOW_FULLSCREEN)

    def on_mouse(event, x, y, flags, param):
        if event == cv2.EVENT_LBUTTONDOWN:
            zoom_state["center"] = (
                clamp(x / max(1, param["width"]), 0.0, 1.0),
                clamp(y / max(1, param["height"]), 0.0, 1.0),
            )
            if APPLY_CROSS_IMMEDIATELY or zoom_state["level"] <= 1.0:
                apply_focus_and_zoom(crop_element, zoom_state, zoom_overlays)

    frame_info = {"width": OUTPUT_WIDTH, "height": OUTPUT_HEIGHT}
    cv2.setMouseCallback(WINDOW_NAME, on_mouse, frame_info)

    print("RTSP server running at: rtsp://<this-pi-ip>:8554/stream")
    print("Preview running. Keys: '=' or '+' to zoom in, '-' to zoom out, arrows/click to move crosshair, 'q' or Esc to exit.")

    try:
        while True:
            sample = appsink.emit("try-pull-sample", Gst.SECOND // 2)
            if sample is None:
                # Drain bus for any errors
                msg = bus.timed_pop_filtered(0, Gst.MessageType.ERROR | Gst.MessageType.WARNING)
                if msg:
                    on_bus_message(bus, msg)
                continue

            buf = sample.get_buffer()
            caps = sample.get_caps()
            if caps:
                s = caps.get_structure(0)
                frame_info["width"] = s.get_value("width")
                frame_info["height"] = s.get_value("height")

            ok, mapinfo = buf.map(Gst.MapFlags.READ)
            if not ok:
                continue
            frame = np.frombuffer(mapinfo.data, dtype=np.uint8).reshape(
                (frame_info["height"], frame_info["width"], 3)
            )
            frame = frame.copy()  # make writable for overlays
            buf.unmap(mapinfo)

            draw_overlay(frame, zoom_state)
            # Write to recording if active (restarts if size changed)
            if recorder["writer"] is not None:
                if recorder.get("size") != (frame.shape[1], frame.shape[0]):
                    stop_recording(recorder)
                else:
                    recorder["writer"].write(frame)
            cv2.imshow(WINDOW_NAME, frame)

            key = cv2.waitKey(1) & 0xFF
            if key in (ord("q"), 27):
                break
            # Handle arrows/zoom first so arrow-up (82) does not collide with 'R'
            if handle_key(key, zoom_state, crop_element, zoom_overlays):
                continue
            if key in (ord("r"), ord("R")) and key not in (81, 82, 83, 84):
                if recorder["writer"] is None:
                    start_recording(frame_info, recorder)
                else:
                    stop_recording(recorder)
                continue
    finally:
        producer.set_state(Gst.State.NULL)
        stop_recording(recorder)
        cv2.destroyAllWindows()
        try:
            if os.path.exists(SHM_SOCKET_PATH):
                os.unlink(SHM_SOCKET_PATH)
        except OSError:
            pass
        print("Exited.")


if __name__ == "__main__":
    main()
