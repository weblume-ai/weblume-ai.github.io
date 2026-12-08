"""Jarvis wake listener and ears: two claps or "Hey Jarvis" opens Jarvis, then what you say is turned into text
with Whisper on the GPU (faster-whisper, large-v3-turbo) and handed to Jarvis.
The microphone audio stays on this laptop: it's kept in memory only while you talk, never saved or sent anywhere.
Runs from Windows startup (Jarvis only, light): the app's small server starts only when Jarvis is called,
without the company server or the full Phainora AI window.
  python jarvis_listener.py --test   prints the live levels, to tune CLAP_PEAK for your mic"""
import collections, ctypes, difflib, json, os, queue, re, secrets, socket, subprocess, sys, threading, time, urllib.parse, urllib.request
from pathlib import Path
import numpy as np
import sounddevice as sd
from openwakeword.model import Model

URL = "http://127.0.0.1:8787"
RATE, CHUNK = 16000, 1280             # 80 ms blocks, what openWakeWord expects
WAKE_SCORE = float(os.environ.get("JARVIS_WAKE", 0.5))
CLAP_PEAK = float(os.environ.get("JARVIS_CLAP", 0.75))  # peak level of a clap (0..1); his claps reach 0.9+, keys/desk knocks ~0.5 opened it (2026-11-26)
CLAP_DECAY = 0.35                     # the next 80 ms must be this much quieter (a clap dies at once, speech doesn't)
CL = {"prev": 0.0, "pend": None, "double": None}  # clap state between blocks
CLAP_OVER_ROOM = 12                   # and this many times louder than the room (music or a video playing passed at 8)
GAIN = int(os.environ.get("JARVIS_GAIN", 4))         # voice boost before the wake-word model
COOLDOWN = 5
TEST = "--test" in sys.argv


def server_up():
    try:
        urllib.request.urlopen(URL + "/api/health", timeout=2)
        return True
    except Exception:
        return False


def start_server():
    """The app's own small Node server, hidden, with no browser and no company server."""
    root = Path(__file__).resolve().parent.parent
    subprocess.Popen(["node", str(root / "server" / "proxy.js")], cwd=root, creationflags=subprocess.CREATE_NO_WINDOW,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(30):
        time.sleep(0.5)
        if server_up():
            return True
    return False


LOG = Path(__file__).with_name("jarvis_listener.log")


def log(line):
    """Near misses and triggers, so a call that did nothing can be tuned (last ~500 lines kept)."""
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()[-500:] if LOG.exists() else []
        LOG.write_text("\n".join(lines + [time.strftime("%H:%M:%S ") + line]) + "\n", encoding="utf-8")
    except OSError:
        pass


LAUNCHED = [0.0]


def open_jarvis(why):
    print("open:", why, flush=True)
    log("OPEN " + why)
    if not server_up() and not start_server():
        return
    try:  # an open Phainora AI window shows Jarvis itself
        req = urllib.request.Request(URL + "/api/jarvis", data=b"{}", headers={"Content-Type": "application/json"})
        if json.load(urllib.request.urlopen(req, timeout=3)).get("page"):
            return
    except Exception:
        pass
    if time.time() - LAUNCHED[0] < 20:  # a window is still starting: claps again mustn't open a second one
        return
    LAUNCHED[0] = time.time()
    u = URL + "/?jarvis"  # Edge first: it has the natural Microsoft voices (Shakir); the keys come from the server's settings
    if subprocess.call(f'start "" msedge --app="{u}" --window-size=1280,860', shell=True):
        subprocess.call(f'start "" chrome --app="{u}" --window-size=1280,860', shell=True)


PRE_ROLL = 8       # blocks (80 ms each) kept from before a request starts
SPEECH = 0.002      # raw loudness that counts as talking: NVIDIA Broadcast mutes the room (~0.00002) and keeps the voice quiet (~0.005)
END_QUIET, NO_SPEECH, MAX_TALK = 1.1, 6.0, 25.0   # seconds: pause that ends a request, wait for a first word, longest request
JUNK = {"", "اشتركوا في القناة", "ترجمة نانسي قنقر", "شكرا للمشاهدة", "Thank you."}  # what Whisper invents from silence


# words he says often, so Whisper leans toward them when the sound is unclear
HINTS = ("يا جارفيس، افتح كروم، افتح يوتيوب، شغل أغنية، وقف الفيديو، كمل، اللي بعده، علي الصوت، وطي الصوت، اقفل سبوتيفاي، "
         "افتح ديسكورد، واتساب، جيميل، اكتب، فكرني، دور على، اضغط على، غير اسمي، الجو عامل ايه. "
         "Jarvis, Claude, Chrome, YouTube, Spotify, Discord, WhatsApp, Gmail, Kaggle, Phainora, Weblume.")


HINTS_EN = "Jarvis, open Chrome, open YouTube, play a song on Spotify, pause, next, volume up, Discord, WhatsApp, Gmail, Claude, Kaggle, Phainora, Weblume."


class Ears:
    """Whisper on the GPU. Loads in the background, so a missing GPU or library only means: no ears (the page then uses the browser's)."""
    def __init__(self):
        self.model = None

    def load(self):
        try:
            for d in (Path(sys.prefix) / "Lib" / "site-packages" / "nvidia").glob("*/bin"):
                os.add_dll_directory(str(d))  # cuBLAS / cuDNN from the pip wheels; CTranslate2 also looks on PATH
                os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")
            from faster_whisper import WhisperModel
            # large-v3, not turbo: turbo's cut-down decoder mishears Egyptian Arabic more ("شغل اوني"); ~1 s on the RTX 4060
            self.model = WhisperModel("large-v3", device="cuda", compute_type="int8_float16")
            log("whisper ready")
        except Exception as e:
            log(f"whisper not loaded: {e}")

    def peek(self, frames):
        """A fast look while Jarvis talks: is this him, or Jarvis's own voice from the speakers? Language found, not forced:
        Jarvis speaks English only, so Arabic is always him."""
        if not self.model:
            return False
        audio = np.concatenate(frames).astype(np.float32) / 32768
        audio *= 0.9 / max(float(np.abs(audio).max()), 1e-4)
        segs, info = self.model.transcribe(audio, beam_size=1, vad_filter=True)
        said = " ".join(s.text.strip() for s in segs)
        return bool(NAME.search(said)) and his_words(said, info.language)

    def text(self, frames, need_name=False):
        audio = np.concatenate(frames).astype(np.float32) / 32768
        audio *= 0.9 / max(float(np.abs(audio).max()), 1e-4)  # even out a quiet mic without clipping (a fixed boost distorted Arabic)
        local = {}
        if self.model:  # English: heard as English (forcing Arabic turned it into Arabic letters or a translation)
            lang, prob, _ = self.model.detect_language(audio)
            if lang == "en" and prob > 0.5:
                segs, _ = self.model.transcribe(audio, language="en", beam_size=5, vad_filter=True, initial_prompt=HINTS_EN)
                wt = " ".join(x.text.strip() for x in segs).strip()
                return "" if wt.strip(" .,") in JUNK or (need_name and not NAME.search(wt)) else wt
        if need_name and self.model:  # his rule: no "Jarvis" in it, not for Jarvis. Checked on the GPU first, so noise never reaches Gemini
            segs, _ = self.model.transcribe(audio, language="ar", beam_size=5, vad_filter=True, initial_prompt=HINTS)
            wt = " ".join(x.text.strip() for x in segs).strip()
            if not NAME.search(wt):
                return ""
            if len(re.findall(r"[A-Za-z]", wt)) > 2 * len(re.findall(r"[؀-ۿ]", wt)):
                return wt  # English: Whisper is right, no wait for Gemini
            g = {}
            gt = threading.Thread(target=lambda: g.update(t=gemini_text(audio)), daemon=True)
            gt.start()
            gt.join(GEMINI_WAIT)  # Gemini keeps his Egyptian words; when it's slow or out of quota, Whisper's text it is
            t = g.get("t") or ""
            return wt if not t or t.startswith("-") else t

        def whisper():  # runs alongside Gemini, so a failed or slow Gemini costs nothing extra
            segs, _ = self.model.transcribe(audio, language="ar", beam_size=5, vad_filter=True, initial_prompt=HINTS)
            local["t"] = " ".join(s.text.strip() for s in segs).strip()
        w = threading.Thread(target=whisper, daemon=True) if self.model else None
        if w:
            w.start()
        g = {}
        gt = threading.Thread(target=lambda: g.update(t=gemini_text(audio)), daemon=True)
        gt.start()
        if w:  # Whisper (~1 s on the GPU) first: when he spoke English it is right, so nobody waits for Gemini
            w.join(4)
            wt = local.get("t", "")
            if wt and len(re.findall(r"[A-Za-z]", wt)) > 2 * len(re.findall(r"[\u0600-\u06FF]", wt)):
                return "" if wt.strip(" .،") in JUNK else wt
        gt.join(GEMINI_WAIT + 0.2)  # Whisper turns Egyptian into wrong Fusha ("هل يمكنك الابتعاد…"); Gemini keeps what he said
        t = g.get("t")
        if t is None and w:  # Gemini slow or down: don't make him wait, Whisper is ready by now
            w.join(10)
            t = local.get("t", "")
            log("(whisper)")
        t = (t or "").strip()
        if t.startswith("-"):  # Gemini's "no speech" answer
            t = ""
        return "" if t.strip(" .،") in JUNK else t


NAME = re.compile(r"جا?ر?[فڤ][يى]?[سز]|jarvis|jervis|javis", re.I)  # Whisper/Gemini spellings of his name for it
SAYING = ["", 0.0]  # what Jarvis is saying out loud and when it started (the voice server sets it)
CUT_CHUNK = 2.5  # while Jarvis works or talks, every this many seconds of sound is checked for his voice


def his_words(text, lang="en"):
    """True when the words are his, not Jarvis's own voice coming back from the speakers."""
    text = text.strip(" .،")
    if not text or text in JUNK:
        return False
    said, t = SAYING
    if lang == "ar" or re.search(r"[؀-ۿ]", text) or time.time() - t > 6 + len(said) / 12:
        return True  # Arabic, or Jarvis isn't talking right now
    mine = set(re.findall(r"\w+", said.lower())) | {"sir", "jarvis"}
    return len([w for w in re.findall(r"\w+", text.lower()) if w not in mine]) >= 2


GEMINI_WAIT = 2.5  # seconds; Gemini answers in ~2 s, past that Whisper's text is used (3.5 made every request feel slow)
GEMINI_EARS = ("gemini-3.5-flash", "gemini-flash-lite-latest", "gemini-3.1-flash-lite")
BUSY = {}
SETTINGS = Path(__file__).resolve().parent.parent / "weblume-settings.json"  # the app's saved keys (git-ignored)
EARS_PROMPT = ("Transcribe exactly what the speaker says to his voice assistant Jarvis. He speaks Egyptian Arabic, often mixed "
               "with English words. Write Arabic words in Arabic script as he says them (Egyptian, never rewritten into Fusha) and "
               "English words (app, site and song names) in English. Names he uses: Jarvis, Claude, Chrome, YouTube, Spotify, "
               "Discord, WhatsApp, Gmail, Kaggle, Colab, Phainora, Weblume, Liner, Stremio, Ollama, GitHub. "
               "Output only the transcript. If there is no clear human speech (only music, noise or a video), output exactly: -")


def gemini_text(audio):
    """Gemini's free tier hears Egyptian Arabic far better than Whisper. None = no key or no answer, so Whisper takes over."""
    import base64, io, wave
    try:
        key = json.loads(SETTINGS.read_text(encoding="utf-8")).get("keys", {}).get("gemini", "")
    except Exception:
        key = ""
    if not key:
        return None
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(RATE)
        w.writeframes((audio * 32767).astype(np.int16).tobytes())
    body = json.dumps({"contents": [{"parts": [{"text": EARS_PROMPT},
                                               {"inline_data": {"mime_type": "audio/wav", "data": base64.b64encode(buf.getvalue()).decode()}}]}],
                       "generationConfig": {"temperature": 0}})
    end = time.time() + GEMINI_WAIT
    for model in GEMINI_EARS:  # measured 2026-11-25: 3.5-flash 2.3 s and the most exact, but its free tier runs out (429)
        if BUSY.get(model, 0) > time.time() or time.time() > end - 0.3:
            continue
        try:
            req = urllib.request.Request(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                                         data=(body.replace('{"temperature": 0}', '{"temperature": 0, "thinkingConfig": {"thinkingBudget": 0}}')
                                               if "3.5" in model else body).encode(),  # the lite models refuse thinkingConfig (400)
                                         headers={"Content-Type": "application/json", "x-goog-api-key": key})
            parts = json.load(urllib.request.urlopen(req, timeout=end - time.time()))["candidates"][0].get("content", {}).get("parts", [])
            return "".join(p.get("text", "") for p in parts).strip()
        except Exception as e:
            if getattr(e, "code", 0) in (429, 503) or "timed out" in str(e):
                BUSY[model] = time.time() + 120  # out of quota, overloaded or slow: skip it for 2 minutes
            log(f"gemini ears {model}: {str(e)[:120]}")
    return None


# ---- hands: what Jarvis may do on this PC. Only opening and media keys: nothing that deletes, sends, buys or types for you.
TOKEN = secrets.token_hex(16)  # the app's server reads it from .jarvis-token; a web page can't, so no site can drive these
APPS = {"chrome": "chrome", "edge": "msedge", "notepad": "notepad", "calculator": "calc", "paint": "mspaint",
        "explorer": "explorer", "file explorer": "explorer", "settings": "ms-settings:", "task manager": "taskmgr",
        "spotify": "spotify:", "whatsapp": "whatsapp:", "discord": "discord:", "camera": "microsoft.windows.camera:"}
SITES = {"youtube": "https://www.youtube.com", "google": "https://www.google.com", "gmail": "https://mail.google.com",
         "facebook": "https://www.facebook.com", "instagram": "https://www.instagram.com", "tiktok": "https://www.tiktok.com",
         "chatgpt": "https://chatgpt.com", "github": "https://github.com", "netflix": "https://www.netflix.com"}
FOLDERS = {"downloads": "Downloads", "desktop": "Desktop", "documents": "Documents", "pictures": "Pictures",
           "videos": "Videos", "music": "Music", "projects": r"Downloads\Projects"}
KEYS = {"play_pause": 0xB3, "next": 0xB0, "previous": 0xB1, "volume_up": 0xAF, "volume_down": 0xAE, "mute": 0xAD}


CHROME = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
CLOSE = {"google": "chrome", "google chrome": "chrome", "edge": "msedge", "microsoft edge": "msedge", "calculator": "calculatorapp",
         "file explorer": "explorer", "word": "winword", "excel": "excel", "vscode": "code", "visual studio code": "code"}
KEEP = {"explorer", "python", "pythonw", "node", "powershell", "cmd", "system", "svchost", "winlogon", "csrss", "dwm"}  # never closed by voice


VK = {"ctrl": 0x11, "control": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B, "windows": 0x5B, "enter": 0x0D, "return": 0x0D,
      "tab": 0x09, "esc": 0x1B, "escape": 0x1B, "backspace": 0x08, "space": 0x20, "up": 0x26, "down": 0x28, "left": 0x25,
      "right": 0x27, "pageup": 0x21, "pagedown": 0x22, "home": 0x24, "end": 0x23, "f5": 0x74, "f11": 0x7A, "printscreen": 0x2C}
VK.update({c: ord(c.upper()) for c in "abcdefghijklmnopqrstuvwxyz0123456789"})  # no "delete": Jarvis never deletes
MESSAGING = re.compile(r"whatsapp|discord|telegram|messenger|gmail|outlook|instagram|slack|teams|signal|mail", re.I)
SECRETS = re.compile(r"password|passwd|باسورد|كلمة (السر|المرور)|\b(?:\d[ -]?){13,19}\b|cvv", re.I)


LAST_WINDOW = [0]  # the window he was in before Jarvis took focus: typing and keys go back there


def track_window():
    u = ctypes.windll.user32
    h = u.GetForegroundWindow()
    buf = ctypes.create_unicode_buffer(300)
    u.GetWindowTextW(h, buf, 300)
    if h and buf.value and "Phainora AI" not in buf.value and "Jarvis" not in buf.value:
        LAST_WINDOW[0] = h


def focus_back():
    """Bring back his window (its selection stays) before typing into it."""
    h = LAST_WINDOW[0]
    if h and ctypes.windll.user32.IsWindow(h):
        keys("alt")  # Windows lets a program take focus right after a key press
        ctypes.windll.user32.SetForegroundWindow(h)
        time.sleep(0.25)


REMINDERS = Path(__file__).with_name("jarvis-reminders.json")


def load_reminders():
    try:
        return json.loads(REMINDERS.read_text(encoding="utf-8"))
    except Exception:
        return []


def save_reminders(rs):
    REMINDERS.write_text(json.dumps(rs, ensure_ascii=False, indent=1), encoding="utf-8")


def filetime(t):
    return int((t + 11644473600) * 10_000_000)  # Windows' notification times


WATCH = {}  # app name -> time he asked; the next notification from that app is said out loud and sent to his phone


def new_notes(app, since, db=None):
    """Notifications from an app (Claude, WhatsApp...) that came after `since`, oldest first, as 'title: text'."""
    import sqlite3
    import xml.etree.ElementTree as ET
    con = sqlite3.connect(f"file:{Path(db or NOTIFICATIONS).as_posix()}?mode=ro", uri=True, timeout=3)
    try:
        rows = con.execute("select n.Payload from Notification n join NotificationHandler h on h.RecordId = n.HandlerId "
                           "where n.Type = 'toast' and lower(h.PrimaryId) like ? and n.ArrivalTime > ? order by n.ArrivalTime",
                           (f"%{app.replace(' ', '')}%", since)).fetchall()
    finally:
        con.close()
    out = []
    for (payload,) in rows:
        try:
            texts = [" ".join((t.text or "").split()) for t in ET.fromstring(payload).iter("text")]
        except ET.ParseError:
            continue
        out.append(": ".join(t for t in texts if t)[:200])
    return [o for o in out if o]


def watch_loop():
    while True:
        time.sleep(4)
        for app, since in list(WATCH.items()):
            try:
                got = new_notes(app, since)
            except Exception:
                continue
            if got:
                WATCH.pop(app, None)
                log(f"{app} notified ({len(got)})")  # the text itself stays out of the log
                msg = f"Aser, {app.title()} is done. {got[-1]}"
                phone(msg)
                say_now(msg)


PHONE = Path(__file__).with_name(".jarvis-phone")  # git-ignored: {"code": pairing code, "chat": his Telegram chat id}


def phone_state():
    try:
        st = json.loads(PHONE.read_text())
    except (OSError, ValueError):
        st = {}
    if not st.get("code"):
        st["code"] = str(secrets.randbelow(900000) + 100000)
        PHONE.write_text(json.dumps(st))
    return st


def tg_token():
    """His own Telegram bot (free): the token he made with @BotFather, saved as keys.telegram in weblume-settings.json."""
    try:
        token = json.loads(SETTINGS.read_text(encoding="utf-8")).get("keys", {}).get("telegram", "").strip()
    except (OSError, ValueError):
        token = ""
    return token if re.fullmatch(r"\d+:[\w-]{30,}", token) else ""


def telegram(method, voice=None, **params):
    token = tg_token()
    if not token:
        return None
    if voice:  # a voice note: multipart upload of the mp3
        b = "jv" + secrets.token_hex(8)
        nl = "\r\n"
        parts = [f'--{b}{nl}Content-Disposition: form-data; name="{k}"{nl}{nl}{v}{nl}'.encode() for k, v in params.items()]
        parts.append(f'--{b}{nl}Content-Disposition: form-data; name="voice"; filename="jarvis.mp3"{nl}Content-Type: audio/mpeg{nl}{nl}'.encode()
                     + voice + nl.encode())
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=b"".join(parts) + f"--{b}--{nl}".encode(),
                                     headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    else:
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=params.get("timeout", 0) + 15) as r:
        return json.load(r).get("result")


def phone(text):
    """A message to his phone through his Telegram bot."""
    chat = phone_state().get("chat")
    if not chat:
        return False
    try:
        ok = telegram("sendMessage", chat_id=chat, text=text[:3500]) is not None
        spoken = re.sub(r"\s+", " ", re.sub(r"[؀-ۿ]+", " ", text)).strip()[:900]  # his voice speaks English only
        if ok and re.search(r"[A-Za-z]", spoken):
            import asyncio
            import edge_tts

            async def make():
                return b"".join([c["data"] async for c in edge_tts.Communicate(spoken, "en-GB-RyanNeural", pitch="-6Hz").stream() if c["type"] == "audio"])
            telegram("sendVoice", voice=asyncio.run(make()), chat_id=chat)  # he hears Jarvis, not only reads him
        return ok
    except Exception as e:
        log(f"phone: {type(e).__name__}")
        return False


def tg_voice_text(file_id, ears):
    """His voice note from Telegram -> text, with the same ears as the mic."""
    import av
    path = telegram("getFile", file_id=file_id)["file_path"]
    with urllib.request.urlopen(f"https://api.telegram.org/file/bot{tg_token()}/{path}", timeout=30) as r:
        data = r.read()
    import io
    c, rs, out = av.open(io.BytesIO(data)), av.AudioResampler(format="s16", layout="mono", rate=RATE), []
    for fr in c.decode(audio=0):
        out += [x.to_ndarray().reshape(-1) for x in rs.resample(fr)]
    return ears.text([np.concatenate(out).astype(np.int16)]) if out else ""


def phone_loop(ears):
    """What he writes to his bot goes to Jarvis like a spoken request, and the answer goes back to Telegram.
    Only his chat: the first one that sends the pairing code. Anyone else who finds the bot is ignored."""
    offset = 0
    while True:
        try:
            ups = telegram("getUpdates", offset=offset, timeout=50, allowed_updates=["message"])
            if ups is None:
                time.sleep(30)  # no bot token yet
                continue
            for u in ups:
                offset = u["update_id"] + 1
                m = u.get("message") or {}
                chat, text = (m.get("chat") or {}).get("id"), (m.get("text") or "").strip()
                if m.get("voice") and chat == phone_state().get("chat"):
                    text = tg_voice_text(m["voice"]["file_id"], ears)  # he talked: heard like the mic (no name needed here)
                    if not text:
                        phone("Sorry, Aser, I couldn't make that out.")
                        continue
                st = phone_state()
                if not st.get("chat"):
                    if st["code"] in text:
                        st["chat"] = chat
                        PHONE.write_text(json.dumps(st))
                        log("phone paired")
                        phone("Connected, Aser. Write to me here any time.")
                    continue
                if chat != st["chat"] or not text:
                    continue
                log("phone request")
                try:
                    if not json.load(urllib.request.urlopen(URL + "/api/jarvis/hear", timeout=2)).get("page"):
                        phone("Jarvis isn't open on the laptop right now. Clap twice there.")
                        continue
                    req = urllib.request.Request(URL + "/api/jarvis", data=json.dumps({"text": text[:500], "phone": True}).encode(),
                                                 headers={"Content-Type": "application/json"})
                    urllib.request.urlopen(req, timeout=3)
                except Exception as e:
                    log(f"phone request: {type(e).__name__}")
        except Exception as e:
            log(f"telegram: {type(e).__name__}")  # never the URL: it holds the token
            time.sleep(10)


def say_now(text):
    """Jarvis speaks without being asked (a reminder): through an open window, else straight to the speakers.
    It never opens the window by itself: only two claps do."""
    if page_open():
        try:
            req = urllib.request.Request(URL + "/api/jarvis", data=json.dumps({"say": text}).encode(), headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=3)
            return
        except Exception as e:
            log(f"say failed: {e}")
    import asyncio
    import edge_tts
    mp3 = Path(os.environ.get("TEMP", ".")) / "jarvis-say.mp3"
    asyncio.run(edge_tts.Communicate(text, "en-GB-RyanNeural", pitch="-6Hz").save(str(mp3)))
    mci = ctypes.windll.winmm.mciSendStringW  # Windows' own player, no window
    mci(f'open "{mp3}" type mpegvideo alias jvsay', None, 0, 0)
    mci("play jvsay wait", None, 0, 0)
    mci("close jvsay", None, 0, 0)


def reminder_loop():
    """Checks every 15 s; a reminder that came due while the laptop was off is said on the next start."""
    while True:
        try:
            rs, now, left = load_reminders(), time.time(), []
            for r in rs:
                if r["at"] <= now:
                    log(f"reminder: {r['text']}")
                    say_now(f"Sir, a reminder: {r['text']}")
                    time.sleep(8)
                else:
                    left.append(r)
            if len(left) != len(rs):
                save_reminders(left)
        except Exception as e:
            log(f"reminders: {e}")
        time.sleep(15)


def weather(place):
    """Open-Meteo, free and keyless; the place is only sent when he asks."""
    g = json.load(urllib.request.urlopen("https://geocoding-api.open-meteo.com/v1/search?count=1&language=en&name=" + urllib.parse.quote(place), timeout=10))
    if not g.get("results"):
        return f"I couldn't find {place}."
    p = g["results"][0]
    w = json.load(urllib.request.urlopen(f"https://api.open-meteo.com/v1/forecast?latitude={p['latitude']}&longitude={p['longitude']}"
                                         "&current=temperature_2m,apparent_temperature,weather_code,wind_speed_10m"
                                         "&daily=temperature_2m_max,temperature_2m_min,precipitation_probability_max&forecast_days=1&timezone=auto", timeout=10))
    c, d = w["current"], w["daily"]
    sky = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "cloudy", 45: "foggy", 48: "foggy", 51: "drizzle", 61: "light rain",
           63: "rain", 65: "heavy rain", 80: "showers", 95: "thunderstorms"}.get(c["weather_code"], "mixed")
    return (f"{p['name']}: {c['temperature_2m']}°C, feels like {c['apparent_temperature']}°C, {sky}, wind {c['wind_speed_10m']} km/h. "
            f"Today {d['temperature_2m_min'][0]} to {d['temperature_2m_max'][0]}°C, rain chance {d['precipitation_probability_max'][0]}%.")


def foreground_title():
    u = ctypes.windll.user32
    buf = ctypes.create_unicode_buffer(300)
    u.GetWindowTextW(u.GetForegroundWindow(), buf, 300)
    return buf.value


def keys(combo):
    """Press a shortcut like "ctrl+t", "alt+tab" or "enter"."""
    parts = [VK.get(k.strip().lower()) for k in combo.replace(" ", "").split("+")]
    if not parts or None in parts:
        return False
    k = ctypes.windll.user32.keybd_event
    for vk in parts:
        k(vk, 0, 0, 0)
    for vk in reversed(parts):
        k(vk, 0, 2, 0)
    return True


def clipboard(text=None):
    """Read the clipboard's text, or set it (text=str). Windows' own API: PowerShell took ~0.5 s per call."""
    u, k = ctypes.windll.user32, ctypes.windll.kernel32
    u.OpenClipboard.argtypes, u.GetClipboardData.restype = [ctypes.c_void_p], ctypes.c_void_p
    k.GlobalLock.restype, k.GlobalLock.argtypes, k.GlobalUnlock.argtypes = ctypes.c_void_p, [ctypes.c_void_p], [ctypes.c_void_p]
    k.GlobalAlloc.restype, u.SetClipboardData.argtypes = ctypes.c_void_p, [ctypes.c_uint, ctypes.c_void_p]
    for _ in range(10):
        if u.OpenClipboard(None):
            break
        time.sleep(0.03)
    else:
        return ""
    try:
        if text is None:
            h = u.GetClipboardData(13)  # CF_UNICODETEXT
            p = k.GlobalLock(h) if h else None
            try:
                return ctypes.wstring_at(p) if p else ""
            finally:
                if p:
                    k.GlobalUnlock(h)
        u.EmptyClipboard()
        data = text.encode("utf-16-le") + b"\0\0"
        h = k.GlobalAlloc(0x0002, len(data))
        ctypes.memmove(k.GlobalLock(h), data, len(data))
        k.GlobalUnlock(h)
        u.SetClipboardData(13, h)
        return text
    finally:
        u.CloseClipboard()


def selected_text():
    """What he has selected in his window (ctrl+c there), with his own clipboard put back."""
    h = LAST_WINDOW[0]
    cls = ctypes.create_unicode_buffer(256)
    if h:
        ctypes.windll.user32.GetClassNameW(h, cls, 256)
    if re.search(r"Console|CASCADIA|mintty|Terminal", cls.value, re.I):  # ctrl+c there would stop what's running
        return ""
    old = clipboard()
    clipboard("")
    focus_back()
    keys("ctrl+c")
    got = ""
    for _ in range(12):
        time.sleep(0.05)
        got = clipboard()
        if got:
            break
    clipboard(old)
    return got.strip()[:4000]


def type_text(text):
    """Types by pasting, so Arabic works in any app (it replaces what's on the clipboard)."""
    subprocess.run(["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value $env:JV_TXT"], env={**os.environ, "JV_TXT": text},
                   timeout=10, creationflags=subprocess.CREATE_NO_WINDOW)
    time.sleep(0.1)
    keys("ctrl+v")


def first_video(query):
    """The first YouTube result's id, read from the public results page (no key needed)."""
    req = urllib.request.Request("https://www.youtube.com/results?search_query=" + urllib.parse.quote(query),
                                 headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"})
    m = re.search(r'"videoId":"([\w-]{11})"', urllib.request.urlopen(req, timeout=10).read().decode("utf-8", "ignore"))
    return m.group(1) if m else None


def calendar_url(arg):
    when, _, rest = arg.partition("|")
    mins, _, title = rest.partition("|")
    try:
        start = time.mktime(time.strptime(when.strip().replace("T", " "), "%Y-%m-%d %H:%M"))
    except (ValueError, OverflowError, OSError):
        return ""
    if not title.strip():
        return ""
    n = int(mins) if mins.strip().isdigit() else 0
    end = start + 60 * (n if 0 < n <= 1440 else 60)
    f = lambda t: time.strftime("%Y%m%dT%H%M%S", time.localtime(t))
    return "https://calendar.google.com/calendar/render?" + urllib.parse.urlencode({"action": "TEMPLATE", "text": title.strip(), "dates": f(start) + "/" + f(end)})


def whatsapp_url(arg):
    phone, _, text = arg.partition("|")
    if not text.strip():
        return ""
    q = {"text": text.strip()}
    digits = re.sub(r"[^0-9]", "", phone)
    if len(digits) >= 8:
        q["phone"] = digits
    return "whatsapp://send?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote)


NOTIFICATIONS = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft/Windows/Notifications/wpndatabase.db"


def whatsapp_messages(db=NOTIFICATIONS, hours=24):
    """The WhatsApp notifications still in Windows' own list (WhatsApp app or Phone Link), newest first. Read-only: WhatsApp
    itself is never touched, so nothing can get the number banned. A message already dismissed or read on the PC is gone."""
    import sqlite3
    import xml.etree.ElementTree as ET
    since = int((time.time() - hours * 3600 + 11644473600) * 10_000_000)  # Windows FILETIME
    con = sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True, timeout=3)
    try:
        rows = con.execute("select n.Payload from Notification n join NotificationHandler h on h.RecordId = n.HandlerId "
                           "where n.Type = 'toast' and lower(h.PrimaryId) like '%whatsapp%' and n.ArrivalTime > ? "
                           "order by n.ArrivalTime desc limit 40", (since,)).fetchall()
    finally:
        con.close()
    out = []
    for (payload,) in rows:
        try:
            texts = [" ".join((t.text or "").split()) for t in ET.fromstring(payload).iter("text")]
        except ET.ParseError:
            continue
        texts = [t for t in texts if t and t.replace("\xa0", " ").lower() not in ("whatsapp", "whatsapp business")]
        if len(texts) >= 2:
            line = f"{texts[0][:60]}: {texts[1][:200]}"
            if line not in out:
                out.append(line)
    return out[:8]


def browse(url):
    """Websites open in Chrome (his browser), not the Windows default (Edge)."""
    if CHROME.exists():
        subprocess.Popen([str(CHROME), url])
    else:
        os.startfile(url)


class _Rect(ctypes.Structure):
    _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]


class _MonInfo(ctypes.Structure):
    _fields_ = [("size", ctypes.c_ulong), ("mon", _Rect), ("work", _Rect), ("flags", ctypes.c_ulong)]


def monitor_of(h):
    """(left, top, right, bottom) of the screen a window is on (he has two)."""
    info = _MonInfo(size=ctypes.sizeof(_MonInfo))
    ctypes.windll.user32.GetMonitorInfoW(ctypes.windll.user32.MonitorFromWindow(h, 2), ctypes.byref(info))
    r = info.mon
    return r.l, r.t, r.r, r.b


SHOT = [None]  # the screen the last look was taken of, so a click lands on that same screen


def screenshot():
    """The screen his window is on, as a JPEG 1280 wide (enough for the vision model to find a button)."""
    import io
    from PIL import ImageGrab
    SHOT[0] = box = monitor_of(LAST_WINDOW[0] or ctypes.windll.user32.GetForegroundWindow())
    im = ImageGrab.grab(bbox=box, all_screens=True).convert("RGB")
    im.thumbnail((1280, 1280))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=80)
    return buf.getvalue()


def click(fx, fy):
    """Left click at a point given as fractions (0..1) of the screen that was looked at."""
    u = ctypes.windll.user32
    l, t, r, b = SHOT[0] or (0, 0, u.GetSystemMetrics(0), u.GetSystemMetrics(1))
    u.SetCursorPos(int(l + fx * (r - l)), int(t + fy * (b - t)))
    time.sleep(0.05)
    u.mouse_event(2, 0, 0, 0, 0)  # left down
    u.mouse_event(4, 0, 0, 0, 0)  # left up


# the names he says in Arabic -> what the Start menu / SITES call them
AR_NAMES = {"كروم": "chrome", "جوجل كروم": "chrome", "جوجل": "google", "يوتيوب": "youtube", "ديسكورد": "discord", "سبوتيفاي": "spotify",
            "سبوتفاي": "spotify", "واتساب": "whatsapp", "واتس": "whatsapp", "الحاسبة": "calculator", "الاله الحاسبة": "calculator",
            "حاسبة": "calculator", "فيسبوك": "facebook", "فيس بوك": "facebook", "انستجرام": "instagram", "انستا": "instagram",
            "تيك توك": "tiktok", "جيميل": "gmail", "الجيميل": "gmail", "الاعدادات": "settings", "الإعدادات": "settings",
            "نتفليكس": "netflix", "ستيم": "steam", "تيليجرام": "telegram", "تليجرام": "telegram", "الرسام": "paint",
            "المفكرة": "notepad", "النوت باد": "notepad", "الكاميرا": "camera", "ايدج": "edge", "اوبرا": "opera", "زووم": "zoom",
            "فيجوال ستوديو": "visual studio code", "في اس كود": "vscode", "شات جي بي تي": "chatgpt", "جيت هاب": "github",
            "اوتلوك": "outlook", "وورد": "word", "اكسل": "excel", "باور بوينت": "powerpoint", "مدير المهام": "task manager",
            "الملفات": "file explorer", "كاب كات": "capcut", "اوبس": "obs", "لاينر": "liner", "ستريميو": "stremio", "موفي بوكس": "moviebox", "اوبرا جي اكس": "opera gx", "ميدال": "medal", "انفيديا": "nvidia",
            "كلود": "claude", "كلاود": "claude", "cloud": "claude", "cloud app": "claude", "cloudapp": "claude", "كاجل": "kaggle", "كولاب": "colab"}


def english_name(name):
    """«سبوتيفاي» -> spotify; English names pass through."""
    n = re.sub(r"^(برنامج|تطبيق|ال?ابلكيشن|موقع)\s+", "", name.strip().strip("،.!؟?"))
    for k in (n, n.removeprefix("ال"), n.lower()):
        if k in AR_NAMES:
            return AR_NAMES[k]
    return n


class StoreApp:
    """A Microsoft Store app (Claude, WhatsApp...): no .lnk file, Windows opens it by its AppID."""
    def __init__(self, name, app_id):
        self.stem, self.target = name, "shell:AppsFolder\\" + app_id

    def __str__(self):
        return self.target


STORE = []


def store_apps():
    """Store apps from Windows' own Start list, read once."""
    if not STORE:
        try:
            out = subprocess.run(["powershell", "-NoProfile", "-Command", "Get-StartApps | ConvertTo-Json -Compress"],
                                 capture_output=True, text=True, timeout=20, creationflags=0x08000000).stdout
            items = json.loads(out or "[]")
            STORE.extend(StoreApp(a["Name"], a["AppID"]) for a in (items if isinstance(items, list) else [items]) if "!" in a.get("AppID", ""))
        except Exception as e:
            log(f"store apps: {e}")
    return STORE


def find_app(name):
    """The Start menu shortcut whose name best matches (installed programs only)."""
    name = name.lower().strip()
    roots = [Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
             Path(os.environ.get("PROGRAMDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
             Path.home() / "Desktop", Path.home() / r"OneDrive\Documentos\Desktop"]
    best, every = None, {}
    apps = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs"  # per-user installs with no Start menu entry (Stremio...)
    exes = [e for e in apps.glob("*/*.exe") if not re.search(r"uninst|update|helper|crash|squirrel|elevate|runtime|service", e.stem, re.I)] if apps.exists() else []
    for root in roots + [None, "store"]:
        for lnk in store_apps() if root == "store" else (root.rglob("*.lnk") if root.exists() else []) if root else exes:
            stem = lnk.stem.lower()
            if "uninstall" in stem:
                continue
            every.setdefault(stem, lnk)
            score = 3 if stem == name else 2 if stem.startswith(name) else 1 if name in stem else 0
            if score and (best is None or score > best[0] or (score == best[0] and len(stem) < len(best[1].stem))):
                best = (score, lnk)
    if best:
        return best[1]
    # a misheard or "corrected" name (he said Liner, it became "linear"): the closest installed app name
    close = difflib.get_close_matches(name, every, n=1, cutoff=0.7)
    return every[close[0]] if close else None


def act(action, arg, confirmed=False):
    """Run one Jarvis action; returns what happened, for Jarvis to say,
    or ("CONFIRM", label) when it waits for his click on yes (sending in a chat, shutting down)."""
    arg = str(arg or "").strip()[:500]
    if action == "play_youtube":
        vid = first_video(arg)
        if not vid:
            return f"I couldn't find {arg} on YouTube."
        browse(f"https://www.youtube.com/watch?v={vid}")
        return f"Playing {arg} on YouTube."
    if action == "type_text":
        if SECRETS.search(arg):
            return "I don't type passwords or card numbers, sir. Please type those yourself."
        focus_back()  # into his window, over what he selected
        type_text(arg)
        return "Typed it."
    if action == "add_reminder":  # arg: "<unix seconds>|<what>"
        at, _, what = arg.partition("|")
        try:
            at = float(at)
        except ValueError:
            return "I need the time as seconds."
        if not what.strip() or at < time.time() - 60:
            return "That time has already passed."
        rs = load_reminders() + [{"at": at, "text": what.strip()[:300]}]
        save_reminders(sorted(rs, key=lambda r: r["at"]))
        return f"Reminder set for {time.strftime('%A %H:%M', time.localtime(at))}: {what.strip()}."
    if action == "calendar_add":  # arg: "<YYYY-MM-DD HH:MM>|<minutes>|<title>"; opens Google Calendar filled in, he presses Save
        url = calendar_url(arg)
        if not url:
            return "I need the date, time and title."
        browse(url)
        return "The event is ready in your calendar, sir. Press save."
    if action == "whatsapp_draft":  # arg: "<phone or empty>|<message>"; WhatsApp opens with it typed, he presses Send
        url = whatsapp_url(arg)
        if not url:
            return "What should the message say?"
        os.startfile(url)
        return "The message is ready in WhatsApp, sir. You press send."
    if action == "watch_app":
        app = re.sub(r"[^a-z0-9 ]", "", str(arg or "").lower()).strip()
        if not app:
            return "Which app, sir?"
        WATCH[app] = filetime(time.time())
        return f"I'll tell you when {app.title()} is done, sir."
    if action == "phone_message":
        return "Sent to your phone, sir." if phone(str(arg or "")) else "I couldn't reach your phone, sir."
    if action == "read_messages":
        try:
            return "\n".join(whatsapp_messages())
        except Exception as e:
            log(f"messages: {e}")
            return "ERROR"
    if action == "get_selection":
        return selected_text()
    if action == "list_reminders":
        rs = load_reminders()
        return "No reminders." if not rs else " ".join(f"{time.strftime('%a %H:%M', time.localtime(r['at']))}: {r['text']}." for r in rs[:10])
    if action == "cancel_reminder":
        rs = load_reminders()
        keep = [r for r in rs if arg.lower() not in r["text"].lower()] if arg else []
        save_reminders(keep)
        return f"Cancelled {len(rs) - len(keep)} reminder(s)."
    if action == "weather":
        return weather(arg or "Cairo")
    if action == "press_keys":
        focus_back()
        combo = arg.lower().replace(" ", "")
        if "enter" in combo.split("+") and MESSAGING.search(foreground_title()) and not confirmed:
            return ("CONFIRM", f"Press Enter (send) in {foreground_title()[:60]}")
        return "Done." if keys(combo) else f"I don't know the key {arg}."
    if action == "window":
        combo = {"minimize": "win+down", "maximize": "win+up", "switch": "alt+tab", "show_desktop": "win+d",
                 "close": "alt+f4", "new_tab": "ctrl+t", "close_tab": "ctrl+w", "scroll_down": "pagedown", "scroll_up": "pageup",
                 "back": "alt+left", "refresh": "f5", "fullscreen": "f11"}.get(arg.lower())
        if not combo:
            return "Unknown window action."
        if combo == "alt+f4":  # same as the X: unsaved work still asks
            VK["f4"] = 0x73
        keys(combo)
        return "Done."
    if action == "system":
        what = arg.lower()
        if what == "lock":
            ctypes.windll.user32.LockWorkStation()
            return "Locked."
        cmd = {"sleep": ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"], "restart": ["shutdown", "/r", "/t", "5"],
               "shutdown": ["shutdown", "/s", "/t", "5"]}.get(what)
        if not cmd:
            return "Unknown system action."
        if not confirmed:
            return ("CONFIRM", what.capitalize() + " the PC")
        subprocess.Popen(cmd, creationflags=subprocess.CREATE_NO_WINDOW)
        return f"{what.capitalize()} in a few seconds, sir."
    if action == "hide_jarvis":  # «اقفل»: a page can't always close its own window, so close it like its X
        h = ctypes.windll.user32.FindWindowW(None, "Phainora AI")
        if h:
            ctypes.windll.user32.PostMessageW(h, 0x0010, 0, 0)  # WM_CLOSE
        return "Closed."
    if action == "move_screen":  # to the other monitor: Jarvis's own window, or the window he's working in
        if arg.lower() == "jarvis":
            h = ctypes.windll.user32.FindWindowW(None, "Phainora AI")
            if not h:
                return "Jarvis's window isn't open."
            keys("alt")
            ctypes.windll.user32.SetForegroundWindow(h)
            time.sleep(0.2)
        else:
            focus_back()
        keys("win+shift+right")  # Windows' own shortcut; with two screens it flips between them
        return "Moved to the other screen."
    if action in ("open_app", "close_app"):
        arg = english_name(arg)
    if action == "open_app":
        key = arg.lower()
        if key in SITES:
            return act("open_website", SITES[key])
        lnk = find_app(arg)
        target = str(lnk) if lnk else APPS.get(key)
        if not target:
            return f"I couldn't find an app called {arg}."
        os.startfile(target)
        return f"Opened {lnk.stem if lnk else arg}."
    if action == "open_website":
        url = SITES.get(arg.lower(), arg)
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        if not re.match(r"^https?://[\w.-]+\.[a-z]{2,}(/\S*)?$", url, re.I):
            return "That doesn't look like a website address."
        browse(url)
        return f"Opened {url} in Chrome."
    if action in ("search_google", "search_youtube"):
        base = "https://www.google.com/search?q=" if action == "search_google" else "https://www.youtube.com/results?search_query="
        browse(base + urllib.parse.quote(arg))
        return f"Searching for {arg}."
    if action == "close_app":
        name = re.sub(r"[^a-z0-9 ]", "", arg.lower()).strip()
        proc = CLOSE.get(name, name)
        if not proc or proc in KEEP:
            return f"I won't close {arg}."
        # CloseMainWindow is the same as clicking X: an app with unsaved work still asks to save
        r = subprocess.run(["powershell", "-NoProfile", "-Command",
                            "$n=$env:JV_APP; $p=Get-Process | ? { $_.ProcessName -like \"*$n*\" -and $_.MainWindowHandle -ne 0 }; "
                            "$p | % { [void]$_.CloseMainWindow() }; $p.Count"],
                           capture_output=True, text=True, timeout=15, env={**os.environ, "JV_APP": proc},
                           creationflags=subprocess.CREATE_NO_WINDOW)
        n = (r.stdout.strip().splitlines() or ["0"])[-1]
        return f"Closed {arg}." if n not in ("", "0") else f"{arg} isn't open."
    if action == "open_folder":
        sub = FOLDERS.get(arg.lower())
        if not sub:
            return f"I only open these folders: {', '.join(FOLDERS)}."
        p = Path.home() / sub
        if not p.exists() and sub in ("Desktop", "Documents"):
            p = Path.home() / "OneDrive" / ("Documentos" if sub == "Documents" else r"Documentos\Desktop")
        os.startfile(str(p))
        return f"Opened {arg}."
    if action == "click_at":  # "x,y" as fractions of the screen; the server found the spot and asked first when it was risky
        fx, fy = (float(v) for v in arg.split(","))
        if not (0 <= fx <= 1 and 0 <= fy <= 1):
            return "That point is off the screen."
        click(fx, fy)
        return "Clicked."
    if action == "media":
        vk = KEYS.get(arg.lower())
        if vk is None:
            return "Unknown media key."
        for _ in range(5 if arg.startswith("volume") else 1):
            ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
            ctypes.windll.user32.keybd_event(vk, 0, 2, 0)
        return "Done."
    return "I can't do that yet."


SAID = {}  # short lines already spoken -> their mp3, so they play at once next time
COMMON = ["Done, sir.", "Yes, sir?", "You're up late, Aser. How can I help?", "Good morning, Aser. How can I help?",
          "Good afternoon, Aser. How can I help?", "Good evening, Aser. How can I help?", "Goodbye, sir.", "That didn't work, sir.", "Playing, sir.", "Paused, sir.", "Next one, sir.",
          "Muted, sir.", "Going back, sir.", "Alright, sir. I won't.", "I need your yes on the screen, sir."]


def remember_voice(text, mp3):
    if len(text) <= 100 and mp3:
        if len(SAID) >= 300:
            SAID.pop(next(iter(SAID)))  # the oldest
        SAID[text] = mp3


def warm_voice():
    """The common lines made once at start, in the background."""
    import asyncio
    import edge_tts

    async def make(t):
        return b"".join([c["data"] async for c in edge_tts.Communicate(t, "en-GB-RyanNeural", pitch="-6Hz").stream() if c["type"] == "audio"])
    for t in COMMON:
        try:
            remember_voice(t, asyncio.run(make(t)))
        except Exception:
            pass


def voice_server():
    """Ryan's voice kept warm on 127.0.0.1:8788 (edge-tts already loaded), so a reply starts ~2 s sooner than starting edge-tts each time."""
    import asyncio
    import edge_tts
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Voice(BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            if self.path not in ("/tts", "/do") or not 0 < n <= 20000:
                return self.send_error(400)
            body = json.loads(self.rfile.read(n))
            if self.path == "/do":  # only the app's server has the token
                if not secrets.compare_digest(self.headers.get("X-Jarvis-Token", ""), TOKEN):
                    return self.send_error(403)
                try:  # "confirmed" only arrives after his click on yes (the page adds it; the model can't)
                    msg = act(str(body.get("action", "")), body.get("arg"), confirmed=body.get("confirmed") is True)
                except Exception as e:
                    msg = f"That didn't work: {e}"
                private = body.get('action') in ('read_messages', 'get_selection', 'type_text', 'whatsapp_draft', 'phone_message')  # his messages and texts stay out of the log file
                log(f"do {body.get('action')} {'(hidden)' if private else repr(body.get('arg'))}: {f'({len(str(msg))} chars)' if private else msg}")
                if isinstance(msg, tuple):
                    out = json.dumps({"result": "Waiting for his yes on the screen.",
                                      "confirm": {"action": body.get("action"), "arg": body.get("arg"), "label": msg[1]}}).encode()
                else:
                    out = json.dumps({"result": msg}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                return self.wfile.write(out)
            text = str(body.get("text", ""))[:1500]

            async def speak():
                out = b""
                async for c in edge_tts.Communicate(text, "en-GB-RyanNeural", pitch="-6Hz").stream():
                    if c["type"] == "audio":
                        out += c["data"]
                return out
            try:
                audio = asyncio.run(speak())
            except Exception:
                return self.send_error(502)
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.end_headers()
            self.wfile.write(audio)

        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            if u.path == "/tts":  # streamed: the first words play while the rest is still being made
                text = urllib.parse.parse_qs(u.query).get("text", [""])[0][:1500]
                if not text.strip():
                    return self.send_error(400)
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.end_headers()
                SAYING[:] = [text, time.time()]
                if text in SAID:  # a short line said before ("Done, sir."): no 1.2 s wait for Microsoft's voice service
                    return self.wfile.write(SAID[text])
                got = []

                async def stream():
                    async for c in edge_tts.Communicate(text, "en-GB-RyanNeural", pitch="-6Hz").stream():
                        if c["type"] == "audio":
                            got.append(c["data"])
                            self.wfile.write(c["data"])
                            self.wfile.flush()
                try:
                    asyncio.run(stream())
                    remember_voice(text, b"".join(got))
                except Exception:
                    pass
                return
            if u.path == "/shot":  # the screen, for Jarvis's eyes (token only)
                if not secrets.compare_digest(self.headers.get("X-Jarvis-Token", ""), TOKEN):
                    return self.send_error(403)
                focus_back()  # his window in front of Jarvis's, so the look (and the click after it) is on what he sees
                png = screenshot()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.end_headers()
                return self.wfile.write(png)
            self.send_error(404)

        def log_message(self, *a):
            pass
    try:
        ThreadingHTTPServer(("127.0.0.1", 8788), Voice).serve_forever()
    except OSError as e:
        log(f"voice server: {e}")


def post_text(text):
    try:
        req = urllib.request.Request(URL + "/api/jarvis", data=json.dumps({"text": text}).encode(), headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3)
    except Exception as e:
        log(f"post failed: {e}")


def post_hush():
    try:
        req = urllib.request.Request(URL + "/api/jarvis", data=b'{"hush": true}', headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=3)
    except Exception as e:
        log(f"hush failed: {e}")


def hear_state():
    try:
        return json.load(urllib.request.urlopen(URL + "/api/jarvis/hear", timeout=0.3))
    except Exception:
        return {}


def pick_mic(devices, running):
    """NVIDIA Broadcast's mic while its app runs (it removes room noise, and the thresholds here are tuned for it), whatever
    Windows' default is: with the default on the raw Realtek mic Jarvis stopped hearing him (2026-12-03). None = default."""
    want = os.environ.get("JARVIS_MIC", "real")  # his choice (2026-12-08): the laptop's own mic; Broadcast kept going silent
    if want == "real":
        return raw_mic(devices, 0)
    if USE_RAW[0]:  # Broadcast handed over silence while the real mic heard him: the real mic for the rest of this run
        return raw_mic(devices, 0)
    if want == "NVIDIA Broadcast" and not running:
        return None
    return next((i for i, d in enumerate(devices) if d["max_input_channels"] and want.lower() in d["name"].lower()), None)


def raw_mic(devices, used):
    """The real microphone behind NVIDIA Broadcast, for claps: Broadcast filters a clap out as noise (no clap got through on
    2026-12-03). None = none needed (speech already comes from the raw mic) or none found."""
    if used is None:
        return None
    skip = re.compile(r"broadcast|voice changer|sound mapper|primary sound|stereo mix|virtual", re.I)
    return next((i for i, d in enumerate(devices) if d["max_input_channels"] and not skip.search(d["name"])), None)


def broadcast_running():
    try:
        return "NVIDIA Broadcast" in subprocess.run(["tasklist", "/FI", "IMAGENAME eq NVIDIA Broadcast.exe"], capture_output=True,
                                                    text=True, timeout=10, creationflags=0x08000000).stdout
    except Exception:
        return False


def page_waits():
    return hear_state().get("listen", False)


def page_open():
    return hear_state().get("page", False)


def is_double_clap(times, now):
    """Two claps 0.2-0.8 s apart; the second one is now."""
    return len(times) >= 2 and 0.2 <= now - times[-2] <= 0.8


def main():
    if "--open" in sys.argv:  # the desktop Jarvis shortcut: open it now, no listening
        return open_jarvis("shortcut")
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", 8789))  # one listener only, even if start.bat runs twice
    except OSError:
        return
    if not server_up():  # the small server (~50 MB) waits ready, so the words right after "Hey Jarvis" aren't lost while it starts
        threading.Thread(target=start_server, daemon=True).start()
    model = Model(wakeword_models=["hey_jarvis"], inference_framework="onnx")
    ears = Ears()
    threading.Thread(target=ears.load, daemon=True).start()
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # screenshots and clicks both in real pixels on a scaled display
    except Exception:
        pass
    Path(__file__).with_name(".jarvis-token").write_text(TOKEN)
    threading.Thread(target=voice_server, daemon=True).start()
    threading.Thread(target=warm_voice, daemon=True).start()
    threading.Thread(target=reminder_loop, daemon=True).start()
    threading.Thread(target=watch_loop, daemon=True).start()
    threading.Thread(target=phone_loop, args=(ears,), daemon=True).start()
    room, claps, last, n = 0.02, [], 0.0, 0
    talk = None  # while recording a request: {"frames", "t0", "spoke", "quiet", "wake"}
    before = collections.deque(maxlen=PRE_ROLL)  # the last ~0.6 s, so the first word of a request isn't cut
    start = lambda wake: {"frames": list(before), "t0": time.time(), "spoke": None, "quiet": time.time(), "wake": wake}
    blocks = queue.Queue()
    while True:  # the mic stream, reopened whenever it stalls (another app grabbing the mic froze it on 2026-11-25)
        try:
            device = pick_mic(sd.query_devices(), broadcast_running())
            log(f"mic: {sd.query_devices(device if device is not None else sd.default.device[0])['name']}")
            mic = sd.InputStream(device=device, samplerate=RATE, channels=1, dtype="int16", blocksize=CHUNK,
                                 callback=lambda data, *_: blocks.put(data[:, 0].copy()))
            mic.start()
            raw_dev = raw_mic(sd.query_devices(), device)
            if raw_dev is not None and raw_dev != device:
                try:
                    raw = sd.InputStream(device=raw_dev, samplerate=RATE, channels=1, dtype="int16", blocksize=CHUNK,
                                         callback=lambda data, *_: RAW.__setitem__(0, data[:, 0].copy()))
                    raw.start()
                    RAWS.append(raw)
                    log(f"claps from: {sd.query_devices(raw_dev)['name']}")
                except Exception as e:
                    log(f"raw mic: {e}")
        except Exception as e:
            log(f"mic: {e}")
            time.sleep(3)
            continue
        try:
            while True:
                try:
                    pcm = blocks.get(timeout=2)
                except queue.Empty:
                    log("mic stalled, reopening")
                    break
                if DEAD[0]:
                    DEAD[0] = False
                    log("mic silent, reopening")
                    break
                try:
                    talk, room, claps, last, n = hear(pcm, talk, room, claps, last, n, model, ears, before, start)
                except Exception as e:  # one bad block never stops the listener
                    log(f"error: {e}")
                    talk = None
        finally:
            for m in [mic] + RAWS:
                try:
                    m.close()
                except Exception:
                    pass
            RAWS.clear()
            RAW[0] = None


RAW, RAWS, SROOM, DEAD, USE_RAW = [None], [], [0.002], [False], [False]  # SROOM: the speech mic's own room level (claps use the raw mic's)  # the raw mic's latest 80 ms block (claps), and its open stream


def hear(pcm, talk, room, claps, last, n, model, ears, before, start):
    """One 80 ms block: record a request, or watch for two claps / "Hey Jarvis"."""
    x = pcm.astype(np.float32) / 32768
    peak, rms = float(np.abs(x).max()), float(np.sqrt((x * x).mean()))
    now, n = time.time(), n + 1
    # NVIDIA Broadcast hands over a quiet voice (peaks under 0.15), too quiet for the models: boost it first
    loud = np.clip(pcm.astype(np.int32) * GAIN, -32768, 32767).astype(np.int16)
    if talk is not None:  # recording what you say to Jarvis
        talk["loud"] = max(talk.get("loud", 0), rms)
        if RAW[0] is not None:
            r = RAW[0].astype(np.float32) / 32768
            talk["raw"] = max(talk.get("raw", 0), float(np.sqrt((r * r).mean())))
        talk["frames"].append(pcm.copy())  # the untouched sound for Whisper; it's evened out once at the end
        if rms > max(SPEECH, 2.5 * SROOM[0]):
            talk["spoke"], talk["quiet"] = talk["spoke"] or now, now
        age = now - talk["t0"]
        if len(talk["frames"]) % 4 == 0 and not talk.get("his"):
            st = hear_state()
            if not talk["wake"] and not talk["spoke"] and not st.get("listen"):
                return None, room, claps, last, n  # the page stopped waiting: nothing to record
            talk["busy"] = talk.get("busy") or st.get("busy", False)
        # Jarvis is working or talking: every 2.5 s of sound, is it him cutting in or Jarvis's own voice?
        if talk.get("busy") and not talk.get("his") and talk["spoke"] and now - talk.get("checked", talk["spoke"]) > CUT_CHUNK:
            talk["checked"] = now
            if not ears.peek(talk["frames"]):
                del talk["frames"][:-100]  # not him with the name yet: keep the last 8 s and keep checking
                return talk, room, claps, last, n
            talk["his"] = True
            log("he cut in: Jarvis stops and listens")
            post_hush()
        if (talk["spoke"] and now - talk["quiet"] > END_QUIET) or age > MAX_TALK or (not talk["spoke"] and age > NO_SPEECH):
            heard = ears.text(talk["frames"], need_name=not talk["wake"]) if talk["spoke"] else ""
            log(f"heard: {heard!r} (loudest {talk['loud']:.4f}, needed {max(SPEECH, 2.5 * SROOM[0]):.4f})")
            if talk["loud"] < 0.0003 and talk.get("raw", 0) > 0.01 and not USE_RAW[0]:
                USE_RAW[0] = DEAD[0] = True  # the real mic heard a voice, Broadcast gave silence (it broke on 2026-12-08)
                log(f"speech mic silent while the real mic heard {talk['raw']:.4f}: switching to the real mic")
            if talk.get("busy") and not talk.get("his") and not his_words(heard):
                heard = ""  # Jarvis's own voice from the speakers, not a request
            if heard or talk["wake"]:
                post_text(heard)  # only its name: the page answers "Yes, sir?" and waits
            talk, last = None, time.time()
        return talk, room, claps, last, n
    before.append(pcm.copy())
    if n % 6 == 0:
        track_window()
    if ears.model and n % 4 == 0 and page_waits():  # Jarvis answered and waits for your reply
        return start(False), room, claps, last, n
    score = model.predict(loud).get("hey_jarvis", 0)
    SROOM[0] = 0.98 * SROOM[0] + 0.02 * rms
    if RAW[0] is not None:  # claps are measured on the raw mic: Broadcast's output has them removed
        x = RAW[0].astype(np.float32) / 32768
        peak, rms = float(np.abs(x).max()), float(np.sqrt((x * x).mean()))
    # a clap: loud, sudden (the block before was much quieter) and gone at once (the next block drops sharply).
    # Loud talking, laughing or music stay loud, so they never count (they opened Jarvis by themselves on 2026-11-25).
    clap = False
    if CL["pend"]:
        t0, r0 = CL["pend"]
        CL["pend"] = None
        clap = rms < CLAP_DECAY * r0
        if clap:
            claps = [t for t in claps if now - t < 1.5] + [t0]
            CL["double"] = t0 if is_double_clap(claps, t0) and len(claps) == 2 else None
    sharp = peak > CLAP_PEAK and peak > CLAP_OVER_ROOM * room and rms > 4 * room and CL["prev"] < 0.3 * rms
    if sharp and not clap:
        CL["pend"] = (now, rms)
    else:
        room = 0.98 * room + 0.02 * rms  # slow average of the room's level
    CL["prev"] = rms
    if TEST:
        print(f"peak {peak:.2f}  room {room:.3f}  jarvis {score:.2f}" + ("  CLAP" if clap else ""), flush=True)
    if score > 0.15 or peak > 0.6 * CLAP_PEAK or clap:  # only near-misses: every faint sound flooded the 500-line log (12 rewrites a second)
        log(f"peak {peak:.2f} room {room:.3f} jarvis {score:.2f}" + (" CLAP" if clap else ""))
    # exactly two: wait half a second after the second clap, a third one (a burst of noise) cancels
    if CL["double"] and len(claps) > 2:
        CL["double"] = None
    if CL["double"] and now - CL["double"] > 0.5 and now - last > COOLDOWN:
        last, claps, CL["double"] = now, [], None
        open_jarvis("two claps")
        if ears.model:
            before.clear()  # the claps themselves aren't part of the request
            talk = start(True)
    # only two claps open Jarvis (his choice); "Hey Jarvis" just gets its attention while the window is already open
    if score > WAKE_SCORE and now - last > COOLDOWN:
        last = now
        model.reset()
        if ears.model and page_open():  # "Hey Jarvis, what's the weather": the request right after the name (in the pre-roll; ask() drops it)
            open_jarvis(f"hey jarvis {score:.2f}")  # the open window stops talking at once and listens
            talk = start(True)
    return talk, room, claps, last, n


SAYING[:] = ["Done, sir. Your video is playing now.", time.time()]
assert filetime(0) == 116444736000000000
assert NAME.search("افتح سبوتيفاي يا جارفيس") and NAME.search("open it Jarvis") and NAME.search("جارفس") and not NAME.search("شكرا لكم مرحبا بكم")
assert not his_words("Done sir your video is playing") and his_words("Stop, open Spotify instead") and his_words("وقف") and his_words("x", "ar")
SAYING[:] = ["", 0.0]
assert is_double_clap([1.0, 1.4], 1.4) and not is_double_clap([1.0, 2.5], 2.5) and not is_double_clap([1.4], 1.4) and not is_double_clap([1.0, 1.1], 1.1)
if __name__ == "__main__":
    main()
