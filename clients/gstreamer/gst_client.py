#!/usr/bin/env python3
"""Interop test: GStreamer webrtcbin as the announcer (WHIP form, non-trickle).

Needs: sudo apt install gstreamer1.0-nice python3-gi gir1.2-gst-plugins-bad-1.0
Run with the system python (not the venv):
  /usr/bin/python3 gst_client.py <base-url> <token> <seconds> [ca-cert.pem]
Pass the server's cert.pem as ca-cert when it uses a self-signed certificate.
"""
import sys, json, ssl, urllib.request, urllib.error, gi
gi.require_version('Gst','1.0'); gi.require_version('GstWebRTC','1.0'); gi.require_version('GstSdp','1.0')
from gi.repository import Gst, GstWebRTC, GstSdp, GLib
Gst.init(None)
BASE, TOKEN, SECS = sys.argv[1], sys.argv[2], float(sys.argv[3])
SSL = ssl.create_default_context(cafile=sys.argv[4]) if len(sys.argv) > 4 else None
pipe = Gst.parse_launch(
  "webrtcbin name=w bundle-policy=max-bundle "
  "audiotestsrc is-live=true wave=sine freq=523 volume=0.2 ! audioconvert ! audioresample ! "
  "opusenc ! rtpopuspay pt=111 ! w.")
w = pipe.get_by_name("w"); loop = GLib.MainLoop(); state = {}
def http(method, url, body=None, ctype=None):
    req = urllib.request.Request(url, data=body, method=method, headers={"Authorization": f"Bearer {TOKEN}", **({"Content-Type": ctype} if ctype else {})})
    try:
        with urllib.request.urlopen(req, context=SSL) as r: return r.status, dict(r.headers), r.read().decode()
    except urllib.error.HTTPError as e: return e.code, dict(e.headers), e.read().decode()
    except urllib.error.URLError as e: return 0, {}, f"request failed: {e.reason}"
def on_gather(w, _):
    if w.get_property("ice-gathering-state") != GstWebRTC.WebRTCICEGatheringState.COMPLETE or state.get("sent"): return
    state["sent"] = True
    sdp = w.get_property("local-description").sdp.as_text()
    st, hdr, body = http("POST", BASE + "/api/v1/announce", sdp.encode(), "application/sdp")
    print("POST", st, hdr.get("Location"), flush=True)
    if st != 201: print(body); loop.quit(); return
    state["loc"] = hdr["Location"]
    _, msg = GstSdp.SDPMessage.new_from_text(body)
    w.emit("set-remote-description", GstWebRTC.WebRTCSessionDescription.new(GstWebRTC.WebRTCSDPType.ANSWER, msg), None)
    GLib.timeout_add(int(SECS*1000), stop)
def stop():
    print("DELETE", http("DELETE", BASE + state["loc"])[0]); loop.quit(); return False
def on_offer(p, _):
    reply = p.get_reply()
    offer = reply.get_value("offer") if reply and reply.has_field("offer") else None
    if offer is None:
        print("create-offer failed:", reply.to_string() if reply else "no reply"); loop.quit(); return
    w.emit("set-local-description", offer, None)
def on_neg(w):
    w.emit("create-offer", None, Gst.Promise.new_with_change_func(on_offer, None))
w.connect("on-negotiation-needed", on_neg)
w.connect("notify::ice-gathering-state", on_gather)
w.connect("notify::connection-state", lambda w,_: print("conn", w.get_property("connection-state").value_nick))
pipe.set_state(Gst.State.PLAYING)
GLib.timeout_add(20000, lambda: (print("TIMEOUT"), loop.quit()))
loop.run(); pipe.set_state(Gst.State.NULL)
