"""Fallback MegaUp em janela Chrome/Edge App visível, controlada via CDP (zero-pip)."""
from __future__ import annotations
import base64, hashlib, json, os, socket, struct, subprocess, time, urllib.request
from pathlib import Path
from typing import Callable


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return int(s.getsockname()[1])


def _profile_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".multi-links"))
    p = base / "MultiLinks" / "megaup-browser-profile"; p.mkdir(parents=True, exist_ok=True); return p


class _WebSocket:
    def __init__(self, url: str):
        from urllib.parse import urlparse
        p=urlparse(url); self.sock=socket.create_connection((p.hostname, p.port), timeout=5)
        key=base64.b64encode(os.urandom(16)).decode()
        target = p.path + (("?" + p.query) if p.query else "")
        req=(f"GET {target} HTTP/1.1\r\nHost: {p.hostname}:{p.port}\r\nOrigin: http://127.0.0.1:{p.port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode()); response=b""
        while b"\r\n\r\n" not in response: response += self.sock.recv(4096)
        if b" 101 " not in response.split(b"\r\n",1)[0]: raise OSError("Falha no WebSocket CDP")
        self.ident=0
        self.events=[]
    def send(self, method: str, params: dict|None=None) -> int:
        self.ident+=1; data=json.dumps({"id":self.ident,"method":method,"params":params or {}}).encode(); mask=os.urandom(4)
        head=bytearray([0x81]); n=len(data)
        head += bytes([0x80|n]) if n<126 else (bytes([0x80|126])+struct.pack("!H",n) if n<65536 else bytes([0x80|127])+struct.pack("!Q",n))
        self.sock.sendall(bytes(head)+mask+bytes(b^mask[i%4] for i,b in enumerate(data))); return self.ident
    def recv(self) -> dict:
        def exact(n):
            b=b""
            while len(b)<n: b += self.sock.recv(n-len(b))
            return b
        a,b=exact(2); n=b&127
        if n==126: n=struct.unpack("!H",exact(2))[0]
        elif n==127: n=struct.unpack("!Q",exact(8))[0]
        if b&128: mask=exact(4)
        else: mask=None
        payload=exact(n)
        if mask: payload=bytes(x^mask[i%4] for i,x in enumerate(payload))
        return json.loads(payload.decode("utf-8","replace")) if (a&15)==1 else {}
    def call(self, method: str, params: dict|None=None, timeout: float=8):
        wanted=self.send(method,params); self.sock.settimeout(timeout)
        while True:
            msg=self.recv()
            if msg.get("id")==wanted: return msg.get("result",{})
            if msg.get("method"): self.events.append(msg)
    def close(self):
        try: self.sock.close()
        except OSError: pass


def resolve_app(browser: str, url: str, parse: Callable[[str], str], timeout: int=60) -> str:
    """Abre Chrome/Edge visível em modo App e automatiza os botões como o Elxss."""
    if os.name != "nt": return ""
    port=_free_port(); profile=_profile_dir()
    cmd=[browser,f"--remote-debugging-port={port}","--remote-allow-origins=*",f"--user-data-dir={profile}","--no-first-run","--no-default-browser-check","--disable-extensions","--disable-sync","--window-size=1000,760",f"--app={url}"]
    flags=getattr(subprocess,"CREATE_NO_WINDOW",0)|getattr(subprocess,"CREATE_NEW_PROCESS_GROUP",0)
    proc=subprocess.Popen(cmd,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,creationflags=flags)
    ws=None
    try:
        deadline=time.monotonic()+timeout; endpoint=""
        while time.monotonic()<deadline and proc.poll() is None:
            try:
                pages=json.loads(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list",timeout=1).read())
                page=next((x for x in pages if x.get("type")=="page" and "megaup.net" in x.get("url","")),None) or next((x for x in pages if x.get("type")=="page"),None)
                if page: endpoint=page["webSocketDebuggerUrl"]; break
            except Exception: time.sleep(.25)
        if not endpoint: return ""
        ws=_WebSocket(endpoint); ws.call("Runtime.enable"); ws.call("Page.enable"); ws.call("Network.enable")
        # Injeta a lógica do Elxss de verdade: intervalos persistentes para as
        # duas etapas, inclusive após navegações/reloads do Cloudflare.
        elxss_js="""(()=>{if(window.__multiLinksElxss)return;window.__multiLinksElxss=true;setInterval(()=>{const t=document.querySelector("div.download-timer");const a=t&&t.querySelector("a.btn.btn--primary");if(a&&a.getAttribute('href')&&a.getAttribute('href')!=='#')location.href=a.href;const d=document.querySelector('div#download');const b=d&&d.querySelector('button#btndownload');if(b&&!b.disabled&&!b.classList.contains('disable')&&!b.classList.contains('disabled'))b.click();},500)})()"""
        ws.call("Page.addScriptToEvaluateOnNewDocument",{"source":elxss_js})
        ws.call("Runtime.evaluate",{"expression":elxss_js})
        while time.monotonic()<deadline:
            expression="""(()=>((document.documentElement?document.documentElement.outerHTML:'')+'\n'+location.href))()"""
            try:
                result=ws.call("Runtime.evaluate",{"expression":expression,"returnByValue":True},5)
                dom=result.get("result",{}).get("value","")
                final=parse(dom)
                if final: return final
                # Download por botão normalmente não navega a aba. Capture a
                # URL real pelo evento de rede antes que o Chrome a baixe.
                for event in ws.events:
                    request=event.get("params",{}).get("request",{})
                    candidate=request.get("url","")
                    final=parse(candidate)
                    if final: return final
                ws.events.clear()
            except Exception: pass
            time.sleep(.5)
        return ""
    except (OSError, ValueError, KeyError, json.JSONDecodeError, socket.timeout):
        # Falha no CDP é um fallback indisponível, não um erro inesperado do lote.
        return ""
    finally:
        if ws: ws.close()
        try: proc.terminate(); proc.wait(timeout=3)
        except Exception:
            try: proc.kill()
            except Exception: pass
