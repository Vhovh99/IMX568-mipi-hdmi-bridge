#!/usr/bin/env python3
import gi
import os

gi.require_version("Gst", "1.0")
gi.require_version("GstRtspServer", "1.0")
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")

from gi.repository import Gst, GstRtspServer, Gtk, Gdk

Gst.init(None)

SHM_SOCKET_PATH = "/tmp/camera_h264.sock"


class CameraFactory(GstRtspServer.RTSPMediaFactory):
    """
    RTSP factory that reads encoded H.264 from shared memory and
    wraps it into RTP/H.264 for RTSP clients.
    """
    def __init__(self):
        super().__init__()
        self.set_shared(True)

    def do_create_element(self, url):
        # This pipeline does NOT touch the camera.
        # It just reads H.264 from shmsrc and payloads it.
        pipeline_str = (
            f"shmsrc is-live=true do-timestamp=true socket-path={SHM_SOCKET_PATH} ! "
            "video/x-h264,stream-format=byte-stream ! "
            "h264parse config-interval=1 ! "
            "rtph264pay pt=96 config-interval=1 name=pay0 "
        )

        print("RTSP pipeline:\n", pipeline_str)
        return Gst.parse_launch(pipeline_str)


def on_key_press(widget, event):
    """
    Handle key presses on the preview window.
    Quit on 'q' or 'Esc'.
    """
    key = event.keyval
    if key in (Gdk.KEY_q, Gdk.KEY_Q, Gdk.KEY_Escape):
        print("Key 'q' or 'Esc' pressed, quitting...")
        Gtk.main_quit()
    return False
    
def create_producer_pipeline(window: Gtk.Window) -> Gst.Pipeline:
    """
    Create the producer pipeline:
      libcamerasrc -> tee
        tee. -> preview (gtksink in fullscreen window)
        tee. -> openh264enc -> h264parse -> shmsink
    """
    # Clean old socket if exists
    try:
        if os.path.exists(SHM_SOCKET_PATH):
            os.unlink(SHM_SOCKET_PATH)
    except OSError:
        pass

    pipeline_str = (
        "libcamerasrc ! "
        "video/x-raw,width=1280,height=720,framerate=30/1,format=NV12 ! "
        "tee name=t "

        # Preview branch
        "t. ! queue ! "
        "videoconvert ! "
        "timeoverlay shaded-background=true ! "
        "gtksink name=previewsink sync=false "
        
        # Encoded branch -> shared memory
        "t. ! queue ! "
        "videoconvert ! "
        "timeoverlay shaded-background=true ! "
        "openh264enc bitrate=4000000 gop-size=30 complexity=low rate-control=1 ! "
        "video/x-h264,profile=high,stream-format=byte-stream ! "
        "h264parse config-interval=1 ! "
        f"shmsink socket-path={SHM_SOCKET_PATH} sync=false wait-for-connection=false shm-size=2097152 "
    )

    print("Producer pipeline:\n", pipeline_str)
    pipeline = Gst.parse_launch(pipeline_str)

    # Get gtksink and embed into our fullscreen window
    sink = pipeline.get_by_name("previewsink")
    if sink is None:
        print("Error: 'previewsink' not found in pipeline")
        return pipeline

    widget = sink.get_property("widget")
    if widget is None:
        print("Error: gtksink has no 'widget' property")
        return pipeline

    widget.set_hexpand(True)
    widget.set_vexpand(True)

    # Hide gtksink's own toplevel window (gtk+ Cairo renderer)
    toplevel = widget.get_toplevel()
    if isinstance(toplevel, Gtk.Window):
        toplevel.hide()

    # Add to our window (only once)
    if len(window.get_children()) == 0:
        window.add(widget)
        window.show_all()

    return pipeline
    
def main():
    # Fullscreen preview window
    window = Gtk.Window(title="RTSP Preview")
    window.connect("destroy", lambda w: Gtk.main_quit())
    window.connect("key-press-event", on_key_press)
    window.fullscreen()

    # Create and start producer pipeline
    producer = create_producer_pipeline(window)

    # Add bus watch for errors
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

    ret = producer.set_state(Gst.State.PLAYING)
    if ret == Gst.StateChangeReturn.FAILURE:
        print("Failed to start producer pipeline")
        return

    # Set up RTSP server (reads from shmsrc)
    server = GstRtspServer.RTSPServer()
    server.set_service("8554")
    mounts = server.get_mount_points()
    factory = CameraFactory()
    mounts.add_factory("/stream", factory)  # rtsp://<IP>:8554/stream
    server.attach(None)

    print("RTSP server running at: rtsp://<this-pi-ip>:8554/stream")
    print("Fullscreen preview running. Press 'q' or 'Esc' to exit.")

    Gtk.main()

    # Clean up
    producer.set_state(Gst.State.NULL)
    try:
        if os.path.exists(SHM_SOCKET_PATH):
            os.unlink(SHM_SOCKET_PATH)
    except OSError:
        pass
    print("Exited.")


if __name__ == "__main__":
    main()
