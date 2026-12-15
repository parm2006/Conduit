import ctypes, os, secrets, socket, time, win32gui, win32con
from app.native_streamer import NativeStreamerSender, NativeStreamerReceiver, get_streamer_dll
wc=win32gui.WNDCLASS()
wc.lpszClassName='ConduitABTest'
wc.lpfnWndProc=win32gui.DefWindowProc
win32gui.RegisterClass(wc)
import threading
for mode,remote in [('full',False)]:
    os.environ['CONDUIT_VIDEO_STAGE1']=mode
    key=secrets.token_bytes(32)
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
        s.bind(('127.0.0.1',0))
        port=s.getsockname()[1]
    hwnd=win32gui.CreateWindowEx(0,wc.lpszClassName,'Test',win32con.WS_OVERLAPPEDWINDOW,0,0,1280,720,0,0,0,None)
    events=[]
    sender=NativeStreamerSender(lambda c,m: events.append((c,m)))
    def event(c,m):
        events.append((c,m))
        if c==4: sender.request_keyframe()
    receiver=NativeStreamerReceiver(hwnd,event)
    try:
        if remote: assert sender.enable_client_cursor()
        assert receiver.start(port,key)
        relay=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        relay.bind(('127.0.0.1',0))
        relay.setsockopt(socket.SOL_SOCKET,socket.SO_RCVBUF,8*1024*1024)
        relay.setsockopt(socket.SOL_SOCKET,socket.SO_SNDBUF,8*1024*1024)
        relay.settimeout(.3)
        dropped=[]
        def forward():
            while True:
                try: data,_=relay.recvfrom(2048)
                except socket.timeout: continue
                except OSError: return
                if not dropped and time.monotonic()-t>.7:
                    dropped.append((time.monotonic(),receiver.get_frame_count()))
                    continue
                relay.sendto(data,('127.0.0.1',port))
        threading.Thread(target=forward,daemon=True).start()
        t=time.monotonic()
        assert sender.start(0,'127.0.0.1',relay.getsockname()[1],key,14000,60)
        first=None
        while time.monotonic()-t<3:
            win32gui.PumpWaitingMessages()
            if len(dropped)==1 and receiver.get_frame_count()>dropped[0][1]:
                dropped.append(round((time.monotonic()-dropped[0][0])*1000))
                print("Resumed after dropped datagram in ms",dropped[1])
            if receiver.get_frame_count() and first is None: first=round(1000*(time.monotonic()-t))
            time.sleep(.003)
        print(mode, remote, 'first_ms',first,'sent',sender.get_frame_count(),'presented',receiver.get_frame_count(),events[:6],flush=True)
        stats=get_streamer_dll().streamer_receiver_get_stats
        stats.argtypes=[ctypes.c_void_p,ctypes.c_char_p,ctypes.c_int]
        buf=ctypes.create_string_buffer(4096)
        stats(receiver._handle,buf,len(buf))
        print(buf.value.decode().splitlines()[-2:],flush=True)
    finally:
        sender.stop()
        relay.close()
        receiver.stop()
        sender.destroy()
        receiver.destroy()
        win32gui.DestroyWindow(hwnd)
