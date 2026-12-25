"""Services on the pretend home network 192.168.77.1."""
import asyncio, json, math, sys, fractions
sys.path.insert(0, "/home/claude/homelink/HomeLink/homelink")
from functools import partial
from aiohttp import web
import numpy as np
IP = "192.168.77.1"
# --- speech: the official wyoming library ---
from wyoming.server import AsyncServer, AsyncEventHandler
from wyoming.info import Info, Attribution, TtsProgram, TtsVoice, TtsVoiceSpeaker, AsrProgram, AsrModel, Describe
from wyoming.tts import Synthesize
from wyoming.asr import Transcript, Transcribe
from wyoming.audio import AudioChunk, AudioStart, AudioStop
A = Attribution(name="lab", url="http://lab"); LAST = {"text": ""}; HAVE = {"en_GB-alan-medium"}
INFO = Info(tts=[TtsProgram(name="piper", attribution=A, installed=True, description="Piper", version="1", voices=[TtsVoice(name=k, attribution=A, installed=True, description=k, version=None, languages=[v["language"]["code"]], speakers=[TtsVoiceSpeaker(name=s) for s in v["speaker_id_map"]] or None) for k, v in json.load(open("/tmp/wp/src/wyoming_piper/voices.json")).items()])],
            asr=[AsrProgram(name="faster-whisper", attribution=A, installed=True, description="Whisper", version="1", models=[AsrModel(name="tiny", attribution=A, installed=True, description="tiny", version="1", languages=["en"])])])
class Speech(AsyncEventHandler):
    n = 0
    async def handle_event(self, event):
        if Describe.is_type(event.type): await self.write_event(INFO.event())
        elif Synthesize.is_type(event.type):
            q = Synthesize.from_event(event); LAST["text"] = q.text; LAST["voice"] = q.voice and q.voice.name; open("/tmp/lab-voices", "a").write(f"{LAST['voice']}\n")
            if LAST["voice"] and LAST["voice"] not in HAVE: await asyncio.sleep(12)  # a download, longer than the usual patience
            await self.write_event(AudioStart(rate=22050, width=2, channels=1).event())
            t = np.arange(22050 * 2) / 22050; pcm = (np.sin(2 * math.pi * 440 * t) * 8000).astype("<i2").tobytes()
            for i in range(0, len(pcm), 2048): await self.write_event(AudioChunk(rate=22050, width=2, channels=1, audio=pcm[i:i + 2048]).event())
            await self.write_event(AudioStop().event())
        elif AudioChunk.is_type(event.type): self.n += len(AudioChunk.from_event(event).audio)
        elif AudioStop.is_type(event.type):
            await self.write_event(Transcript(text=LAST["text"] if self.n > 1000 else "").event()); return False
        return True
# --- video: go2rtc's web API with a real WebRTC source behind it ---
from aiortc import RTCPeerConnection, RTCSessionDescription, VideoStreamTrack
from av import VideoFrame
class Bars(VideoStreamTrack):
    n = 0
    async def recv(self):
        pts, base = await self.next_timestamp(); self.n += 1
        img = np.zeros((360, 640, 3), np.uint8); img[:, :, 1] = np.linspace(40, 200, 640).astype(np.uint8); x = (self.n * 8) % 600; img[140:220, x:x + 40] = (255, 180, 40)
        f = VideoFrame.from_ndarray(img, format="rgb24"); f.pts, f.time_base = pts, base; return f
PCS = set()
async def offer(r):
    if r.query.get("src") != "nursery": return web.Response(status=404)
    pc = RTCPeerConnection(); PCS.add(pc)
    await pc.setRemoteDescription(RTCSessionDescription(await r.text(), "offer")); pc.addTrack(Bars())
    await pc.setLocalDescription(await pc.createAnswer()); return web.Response(text=pc.localDescription.sdp, status=201, content_type="application/sdp")
async def streams(_): return web.json_response({"nursery": {"producers": [{"url": "rtsp://admin:cam-secret@192.168.77.9/1"}], "consumers": [None] * len(PCS)}, "driveway": {"producers": [], "consumers": None}})
async def run(app, port): r = web.AppRunner(app, access_log=None); await r.setup(); await web.TCPSite(r, IP, port).start()
async def main():
    from tests.test_modules import FakeOllama
    await run(FakeOllama().app(), 11434)
    g = web.Application(client_max_size=1 << 20); g.router.add_get("/api/streams", streams); g.router.add_post("/api/webrtc", offer); await run(g, 1984)
    for port in (10200, 10300): asyncio.create_task(AsyncServer.from_uri(f"tcp://{IP}:{port}").run(Speech))
    print("lan ready", flush=True); await asyncio.Event().wait()
asyncio.run(main())
